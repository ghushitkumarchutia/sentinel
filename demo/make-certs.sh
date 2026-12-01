#!/bin/sh
set -eu
umask 077

hostname=fixture.sentinel.test
secrets=/local/secrets
fixture=$secrets/fixture
health=/local/fixture-health

mkdir -p "$secrets"
chmod 0700 /local "$secrets"
work=$(mktemp -d "$secrets/.prepare.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM

for name in db-owner db-web db-worker; do
    if [ ! -e "$secrets/$name" ]; then
        openssl rand -hex 32 > "$work/$name"
        chmod 0444 "$work/$name"
        ln "$work/$name" "$secrets/$name"
    fi
    if [ ! -s "$secrets/$name" ]; then
        printf 'Password file %s is empty\n' "$name" >&2
        exit 1
    fi
done

if [ ! -d "$health" ]; then
    mkdir -m 0755 "$work/fixture-health"
    touch "$work/fixture-health/healthy"
    mv -T "$work/fixture-health" "$health"
fi

verify_fixture() {
    openssl verify -x509_strict -purpose sslserver -verify_hostname "$hostname" \
        -CAfile "$1/ca.pem" "$1/leaf.pem"
    openssl x509 -in "$1/leaf.pem" -noout -pubkey > "$work/cert.pub"
    openssl pkey -in "$1/leaf.key" -pubout > "$work/key.pub"
    cmp "$work/cert.pub" "$work/key.pub"
}

if [ -d "$fixture" ]; then
    verify_fixture "$fixture"
    exit 0
fi

bundle=$work/fixture
mkdir "$bundle"
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$work/ca.key"
openssl req -new -x509 -key "$work/ca.key" -out "$bundle/ca.pem" \
    -days 30 -sha256 -subj "/CN=Sentinel Fixture CA" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash"

openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$bundle/leaf.key"
openssl req -new -key "$bundle/leaf.key" -out "$work/leaf.csr" -subj "/CN=$hostname"
printf '%s\n' \
    'basicConstraints=critical,CA:FALSE' \
    'keyUsage=critical,digitalSignature' \
    'extendedKeyUsage=serverAuth' \
    'subjectKeyIdentifier=hash' \
    'authorityKeyIdentifier=keyid:always' \
    "subjectAltName=DNS:$hostname" > "$work/leaf.ext"
openssl x509 -req -in "$work/leaf.csr" -CA "$bundle/ca.pem" -CAkey "$work/ca.key" \
    -CAserial "$work/ca.srl" -CAcreateserial -out "$bundle/leaf.pem" \
    -days 7 -sha256 -extfile "$work/leaf.ext"
verify_fixture "$bundle"
chmod 0444 "$bundle/ca.pem" "$bundle/leaf.pem"
chmod 0400 "$bundle/leaf.key"
mv -T "$bundle" "$fixture"
