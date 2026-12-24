<?php
/**
 * Plugin Name: OrderRelay fault injection (test stack only)
 * Description: Breaks chosen answers to the integration, and counts what really reached the store.
 *
 * Mounted in the store's web container only, and inactive outside the test stack. A fault is a file on a private
 * Docker volume shared with the scenario runner. No request, header or setting can create one. It names one order
 * and applies only to the integration's API user, whose key works on the private TLS endpoint and nowhere else.
 */
defined( 'ABSPATH' ) || exit;

if ( 'test' === getenv( 'ORDERRELAY_MODE' ) ) {
	add_filter( 'rest_pre_dispatch', 'orderrelay_fault_before', 10, 3 );
	add_filter( 'woocommerce_rest_pre_insert_shop_order_object', 'orderrelay_fault_refuse' );
	add_filter( 'rest_post_dispatch', 'orderrelay_fault_after', 10, 3 );
	add_filter( 'rest_pre_serve_request', 'orderrelay_fault_serve', 10, 2 );
	add_action( 'woocommerce_order_status_changed', 'orderrelay_journal_status', 10, 3 );
}

/*
 * Seconds. Only a safety net: disarm() ends a hold. It must outlast a restart of Odoo on a busy machine, because the
 * store announces the held change when the request ends, does so once, and nobody would hear it before that.
 */
const ORDERRELAY_HOLD_LIMIT = 180;

/** One line per event, readable by the scenarios. This is the count that does not depend on Odoo. */
function orderrelay_journal( $order_id, $event, $values ) {
	$entry = array( 'at' => microtime( true ), 'event' => $event, 'user' => wp_get_current_user()->user_login ) + $values;
	file_put_contents( orderrelay_journal_file( $order_id ), wp_json_encode( $entry ) . "\n", FILE_APPEND | LOCK_EX );
}

function orderrelay_journal_file( $order_id ) {
	return '/var/orderrelay/captures/' . (int) $order_id . '.journal';
}

/** The order addressed by a request of the integration, or 0 for everybody else and every other route. */
function orderrelay_fault_order( $request ) {
	$ours = 'orderrelay-integration' === wp_get_current_user()->user_login;
	return $ours && preg_match( '#^/wc/v3/orders/(\d+)$#', $request->get_route(), $match ) ? (int) $match[1] : 0;
}

/**
 * The armed fault for this order: { "id": "...", "GET": [...], "PUT": [...], "other": 17 }. Each list says what happens
 * to the first, second, ... request with that method after arming. tools/live/faults.py describes the words.
 */
function orderrelay_fault_file( $order_id ) {
	return '/var/orderrelay/faults/' . (int) $order_id . '.json';
}

/** What this request meets, and the plan that says so, if any. */
function orderrelay_fault_step( $order_id, $method ) {
	$file = orderrelay_fault_file( $order_id );
	$plan = is_file( $file ) ? json_decode( file_get_contents( $file ), true ) : null;
	if ( ! $plan ) {
		return array( 'normal', null );
	}
	$journal = orderrelay_journal_file( $order_id );
	$seen    = 0;
	foreach ( is_file( $journal ) ? file( $journal ) : array() as $line ) {
		$entry = json_decode( $line, true );
		$seen += 'request' === $entry['event'] && $entry['plan'] === $plan['id'] && $entry['method'] === $method;
	}
	return array( $plan[ $method ][ $seen ] ?? 'normal', $plan );
}

/** The answer chosen for this HTTP request. Remembered, because it takes effect in different places. */
function orderrelay_fault_answer( $chosen = null ) {
	static $answer = 'normal';
	$answer = $chosen ?? $answer;
	return $answer;
}

/** Counts the request, and answers it before WooCommerce sees it when the plan says so. */
function orderrelay_fault_before( $result, $server, $request ) {
	static $dispatched = 0;
	if ( ! defined( 'REST_REQUEST' ) || $dispatched++ ) {
		return $result; // WooCommerce also uses its REST code internally; only the HTTP request itself counts
	}
	$order_id = orderrelay_fault_order( $request );
	if ( ! $order_id ) {
		return $result;
	}
	list( $answer, $plan ) = orderrelay_fault_step( $order_id, $request->get_method() );
	orderrelay_journal(
		$order_id,
		'request',
		array( 'method' => $request->get_method(), 'answer' => $answer, 'plan' => $plan['id'] ?? null )
	);
	switch ( orderrelay_fault_answer( $answer ) ) {
		case 'unavailable':
			return new WP_Error( 'orderrelay_fault', 'Injected failure', array( 'status' => 503 ) );
		case 'drop':
			header( 'X-Accel-Redirect: /connection-drop' ); // the gateway hangs up without a single byte
			exit;
		case 'html':
			return new WP_REST_Response(); // orderrelay_fault_serve() writes the page
		case 'other':
			return rest_do_request( new WP_REST_Request( 'GET', '/wc/v3/orders/' . (int) $plan['other'] ) );
	}
	return $result;
}

/** WooCommerce's own extension point for refusing a change, used the way a store rule would. */
function orderrelay_fault_refuse( $order ) {
	return 'refuse' === orderrelay_fault_answer()
		? new WP_Error( 'orderrelay_refused', 'Injected refusal', array( 'status' => 400 ) )
		: $order;
}

/** HTTP 200 with a body that is not the promised JSON. */
function orderrelay_fault_serve( $served, $response ) {
	switch ( orderrelay_fault_answer() ) {
		case 'html':
			header( 'Content-Type: text/html; charset=UTF-8' );
			echo '<!doctype html><title>Maintenance</title><p>Back in a minute.</p>';
			return true;
		case 'cut':
			$body = wp_json_encode( $response->get_data() );
			echo substr( $body, 0, intdiv( strlen( $body ), 2 ) );
			return true;
	}
	return $served;
}

/** WooCommerce has done the work and saved it. Keep the answer back until the scenario lets go. */
function orderrelay_fault_after( $response, $server, $request ) {
	$order_id = orderrelay_fault_order( $request );
	if ( ! $order_id || 'hold' !== orderrelay_fault_answer() ) {
		return $response;
	}
	ignore_user_abort( true );
	orderrelay_journal( $order_id, 'held', array( 'status' => $response->get_status() ) );
	$until = microtime( true ) + ORDERRELAY_HOLD_LIMIT;
	while ( is_file( orderrelay_fault_file( $order_id ) ) && microtime( true ) < $until ) {
		usleep( 100000 );
		clearstatcache();
	}
	orderrelay_journal( $order_id, 'released', array() );
	return $response;
}

function orderrelay_journal_status( $order_id, $from, $to ) {
	orderrelay_journal( $order_id, 'status', array( 'from' => $from, 'to' => $to ) );
}
