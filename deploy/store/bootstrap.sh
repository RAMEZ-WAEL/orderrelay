#!/bin/sh
# One container run for the whole store setup. Each step checks before it changes anything.
set -eu
cd /var/www/html
if ! wp core is-installed 2>/dev/null; then
    wp core install --url="http://127.0.0.1:${STORE_PORT}" --title="Paper & Pine" --admin_user=store-admin \
        --admin_password="${STORE_ADMIN_PASSWORD}" --admin_email=store-admin@example.com --skip-email
    wp rewrite structure '/%postname%/'
fi
wp plugin is-active woocommerce 2>/dev/null || wp plugin install /cache/woocommerce.11.4.1.zip --activate
exec wp eval-file /scripts/bootstrap.php
