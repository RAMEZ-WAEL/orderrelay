<?php
/**
 * Plugin Name: OrderRelay demo support
 * Description: Local transport trust, side-effect guards and delivery capture for the demo store.
 *
 * WordPress and WooCommerce core stay unmodified; everything here uses public hooks.
 */
defined( 'ABSPATH' ) || exit;

const ORDERRELAY_HOST = 'odoo.orderrelay.internal';

/*
 * wp_safe_remote_request() rejects hosts that resolve to private addresses. Keep that protection and
 * exempt exactly one host name, which only resolves inside this Compose network.
 */
add_filter(
	'http_request_host_is_external',
	fn( $external, $host ) => ORDERRELAY_HOST === $host ? true : $external,
	10,
	2
);

// Trust the project-local CA for that host only. Verification stays on.
add_filter(
	'http_request_args',
	function ( $args, $url ) {
		if ( ORDERRELAY_HOST === wp_parse_url( $url, PHP_URL_HOST ) ) {
			$args['sslverify']       = true;
			$args['sslcertificates'] = '/etc/orderrelay/ca.pem';
		}
		return $args;
	},
	10,
	2
);

// Synthetic buyers never receive mail, and the storefront offers no payment method.
add_filter( 'pre_wp_mail', '__return_false' );
add_filter( 'woocommerce_available_payment_gateways', '__return_empty_array' );

/*
 * Simulates a lost notification: an order carrying this meta is never announced while it is still
 * open. The order itself is completely ordinary, so only reconciliation can find it.
 */
add_filter(
	'woocommerce_webhook_should_deliver',
	function ( $deliver, $webhook, $arg ) {
		$order = 'order' === $webhook->get_resource() ? wc_get_order( $arg ) : null;
		if ( $order && 'yes' === $order->get_meta( '_orderrelay_drop_notification' ) && 'completed' !== $order->get_status() ) {
			return false;
		}
		return $deliver;
	},
	10,
	3
);

/*
 * Records each genuine delivery (body and headers, no secret) so the replay tool can resend the exact
 * bytes the store produced instead of inventing a payload. WooCommerce derives the delivery ID from the current second,
 * so two changes of one order can share it. The time in the file name keeps both.
 */
add_action(
	'woocommerce_webhook_delivery',
	function ( $http_args, $response, $duration, $arg ) {
		$delivery = $http_args['headers']['X-WC-Webhook-Delivery-ID'];
		$sent_at  = new DateTimeImmutable( 'now', new DateTimeZone( 'UTC' ) );
		$record   = array(
			'order_id' => (int) $arg,
			'status'   => is_wp_error( $response ) ? 0 : (int) wp_remote_retrieve_response_code( $response ),
			'error'    => is_wp_error( $response ) ? $response->get_error_message() : null,
			'sent_at'  => $sent_at->format( 'Y-m-d\TH:i:s.uP' ),
			'headers'  => $http_args['headers'],
			'body'     => $http_args['body'],
		);
		$file = '/var/orderrelay/captures/' . (int) $arg . '-' . preg_replace( '/[^a-zA-Z0-9-]/', '', $delivery ) . $sent_at->format( '-Uu' ) . '.json';
		file_put_contents( $file . '.tmp', wp_json_encode( $record ) );
		rename( $file . '.tmp', $file );
	},
	10,
	4
);
