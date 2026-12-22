FROM nextcloud:33-apache
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/* \
 && a2enmod headers alias \
 && printf '%s\n' \
    'RedirectMatch 301 ^/\.well-known/carddav/?$ https://f-hserver.tail9a8a7f.ts.net/remote.php/dav/' \
    'RedirectMatch 301 ^/\.well-known/caldav/?$ https://f-hserver.tail9a8a7f.ts.net/remote.php/dav/' \
    '<IfModule mod_headers.c>' \
    '    Header always set Strict-Transport-Security "max-age=15552000; includeSubDomains"' \
    '</IfModule>' \
    > /etc/apache2/conf-available/nextcloud-proxy.conf \
 && a2enconf nextcloud-proxy
