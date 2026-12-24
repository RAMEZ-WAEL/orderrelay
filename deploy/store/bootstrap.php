<?php
/**
 * Idempotent store seed, run with `wp eval-file`. Prints one JSON line describing what exists.
 * Every object is looked up by a natural key (SKU, login, topic) before anything is created.
 */
defined( 'WP_CLI' ) || exit;

$options = array(
	'woocommerce_currency'            => 'USD',
	'woocommerce_calc_taxes'          => 'no',
	'woocommerce_enable_coupons'      => 'no',
	'woocommerce_coming_soon'         => 'no',
	'woocommerce_store_address'       => '1 Example Street',
	'woocommerce_default_country'     => 'US:CA',
	'woocommerce_allow_tracking'      => 'no',
	'woocommerce_onboarding_profile'  => array( 'skipped' => true ),
	'woocommerce_task_list_hidden'    => 'yes',
	'woocommerce_show_marketplace_suggestions' => 'no',
	'timezone_string'                 => 'UTC',
	'blogname'                        => 'Paper & Pine Stationery (demo)',
);
foreach ( $options as $option => $value ) {
	update_option( $option, $value );
}

// --- Roles and API users -------------------------------------------------------------------------
// The integration may read and edit orders. It cannot touch products, customers, settings or users.
remove_role( 'orderrelay_integration' );
add_role(
	'orderrelay_integration',
	'OrderRelay integration',
	array_fill_keys(
		array(
			'read', 'read_shop_order', 'read_private_shop_orders', 'edit_shop_order', 'edit_shop_orders',
			'edit_others_shop_orders', 'edit_published_shop_orders', 'edit_private_shop_orders',
		),
		true
	)
);

function orderrelay_user( $login, $role, $first, $last ) {
	$user = get_user_by( 'login', $login );
	$id   = $user ? $user->ID : wp_insert_user(
		array(
			'user_login' => $login,
			'user_pass'  => wp_generate_password( 32 ),
			'user_email' => $login . '@example.com',
			'first_name' => $first,
			'last_name'  => $last,
			'role'       => $role,
		)
	);
	if ( is_wp_error( $id ) ) {
		WP_CLI::error( $id );
	}
	( new WP_User( $id ) )->set_role( $role );
	return $id;
}

function orderrelay_api_key( $user_id, $description, $key, $secret ) {
	global $wpdb;
	$table = $wpdb->prefix . 'woocommerce_api_keys';
	$data  = array(
		'user_id'         => $user_id,
		'description'     => $description,
		'permissions'     => 'read_write',
		'consumer_key'    => wc_api_hash( $key ),
		'consumer_secret' => $secret,
		'truncated_key'   => substr( $key, -7 ),
	);
	$existing = $wpdb->get_var( $wpdb->prepare( "SELECT key_id FROM {$table} WHERE description = %s", $description ) );
	$existing ? $wpdb->update( $table, $data, array( 'key_id' => $existing ) ) : $wpdb->insert( $table, $data );
}

$integration = orderrelay_user( 'orderrelay-integration', 'orderrelay_integration', 'Order', 'Relay' );
$tools       = orderrelay_user( 'demo-tools', 'shop_manager', 'Demo', 'Tools' );
$buyer       = orderrelay_user( 'avery.stone', 'customer', 'Avery', 'Stone' );
orderrelay_api_key( $integration, 'OrderRelay integration', getenv( 'RELAY_API_KEY' ), getenv( 'RELAY_API_SECRET' ) );
orderrelay_api_key( $tools, 'OrderRelay demo tools', getenv( 'TOOLS_API_KEY' ), getenv( 'TOOLS_API_SECRET' ) );

// --- Catalogue -----------------------------------------------------------------------------------
function orderrelay_product( $class, $sku, $name, $price, $parent = 0, $attributes = array() ) {
	$product = wc_get_product( wc_get_product_id_by_sku( $sku ) ) ?: new $class();
	$product->set_sku( $sku );
	if ( $parent ) {
		$product->set_parent_id( $parent );
	} else {
		$product->set_name( $name );
	}
	if ( $price ) {
		$product->set_regular_price( $price );
		$product->set_manage_stock( true );
		if ( ! $product->get_id() ) {
			$product->set_stock_quantity( 10 );
		}
	}
	$product->set_attributes( $attributes );
	$product->set_status( 'publish' );
	$product->save();
	return $product->get_id();
}

$cover = new WC_Product_Attribute();
$cover->set_name( 'Cover' );
$cover->set_options( array( 'Navy', 'Sand' ) );
$cover->set_visible( true );
$cover->set_variation( true );

$planner  = orderrelay_product( 'WC_Product_Variable', 'PLN-2027', '2027 Desk Planner', null, 0, array( $cover ) );
$products = array(
	'NB-A5-DOT'  => array( orderrelay_product( 'WC_Product_Simple', 'NB-A5-DOT', 'A5 Dotted Notebook', '12.50' ), 0 ),
	'PEN-GEL-BK' => array( orderrelay_product( 'WC_Product_Simple', 'PEN-GEL-BK', 'Black Gel Pen', '3.20' ), 0 ),
	'PLN-27-NVY' => array( $planner, orderrelay_product( 'WC_Product_Variation', 'PLN-27-NVY', '', '24.00', $planner, array( 'cover' => 'Navy' ) ) ),
	'PLN-27-SND' => array( $planner, orderrelay_product( 'WC_Product_Variation', 'PLN-27-SND', '', '24.00', $planner, array( 'cover' => 'Sand' ) ) ),
);

// --- One subscription per required topic ---------------------------------------------------------
$delivery_url = 'https://odoo.orderrelay.internal/order_relay/webhook/' . getenv( 'RELAY_INTAKE_KEY' );
$store        = WC_Data_Store::load( 'webhook' );
$webhooks     = array();
foreach ( array( 'order.created', 'order.updated' ) as $topic ) {
	$name = "OrderRelay {$topic}";
	$ids  = $store->search_webhooks( array( 'search' => $name, 'limit' => -1 ) );
	$hook = new WC_Webhook( $ids ? (int) $ids[0] : 0 );
	$hook->set_name( $name );
	$hook->set_topic( $topic );
	$hook->set_delivery_url( $delivery_url );
	$hook->set_secret( getenv( 'RELAY_WEBHOOK_SECRET' ) );
	$hook->set_api_version( 'wp_api_v3' );
	$hook->set_user_id( $integration );
	$hook->set_status( 'active' );
	$hook->set_failure_count( 0 );
	$hook->save();
	foreach ( array_slice( $ids, 1 ) as $extra ) {
		( new WC_Webhook( (int) $extra ) )->delete( true );
	}
	$webhooks[ $topic ] = $hook->get_id();
}

echo wp_json_encode(
	array(
		'buyer'    => array( 'id' => $buyer, 'name' => 'Avery Stone' ),
		'products' => $products,
		'webhooks' => $webhooks,
		'hpos'     => get_option( 'woocommerce_custom_orders_table_enabled' ),
		'versions' => array( 'wordpress' => $GLOBALS['wp_version'], 'woocommerce' => WC_VERSION, 'php' => PHP_VERSION ),
	)
), "\n";
