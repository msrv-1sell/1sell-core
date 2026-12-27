#!/usr/bin/env bash
# Executed only by the synthetic checkout test workflow.
set -euo pipefail
umask 077
export SOURCE_DATE_EPOCH=1798340000 PYTHONHASHSEED=0
fixture_path=$(cd -- "$(dirname -- "$0")" && pwd)
source_path="$1"
checkout_wheels=$(mktemp -d "$RUNNER_TEMP/checkout-wheels.XXXXXXXX")
cp "$fixture_path/legacy-deployment.json" "$checkout_wheels/legacy-deployment.json"

verify() {
    printf '%s  %s\n' "$1" "$2" | sha256sum --strict --check -
}

build_pair() {
    local provider=$1 native_version=$2 native_sha=$3 port_sha=$4 source_sha=$5
    local native="onesell_connector_${provider}-${native_version}-py3-none-any.whl"
    local port="onesell_checkout_legacy_${provider}-0.1.0.dev4-py3-none-any.whl"
    local checkout="$source_path/$provider"
    [[ "$(git -C "$checkout" rev-parse HEAD)" == "$source_sha" ]]
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --retry 2 --max-time 60 --output "$checkout_wheels/$native" \
        "https://github.com/msrv-1sell/1sell-connector-${provider}/releases/download/v${native_version}/${native}"
    verify "$native_sha" "$checkout_wheels/$native"
    cp -R "$checkout/checkout-legacy" "$checkout_wheels/$provider"
    find "$checkout_wheels/$provider" -type f -exec chmod 600 {} +
    python -m pip wheel --no-build-isolation --no-deps --no-index \
        --wheel-dir "$checkout_wheels" "$checkout_wheels/$provider"
    verify "$port_sha" "$checkout_wheels/$port"
}

build_pair yookassa 0.2.2 \
    090fe3941b967945257c34b0f561f3ee0aeb050ce1179657f562aedb2c3fd1ad \
    276dc16a04826769b0a0cde6fcf98bbc307defdf4356868fdcda1f48a0522ad9 \
    5310e8fa20bfbbca25361f3ffa35c66fb32e5d71
build_pair cdek 0.2.1 \
    db90575daab73777ccdb5785a4be50e43b160b97120996c09d242a6b279983b8 \
    6f5acfb1ad9765a6a7a520e55522c924854057e1cc741aab64bf5a09d4093fe6 \
    97897e9a3b16a38641886cee3864d46e00a6591f

merchant_sdk="$source_path/sdk"
merchant_source="$merchant_sdk/examples/merchant-delivery"
merchant_build="$checkout_wheels/merchant"
merchant_wheel="onesell_merchant_delivery-0.1.0.dev1-py3-none-any.whl"
[[ "$(git -C "$merchant_sdk" rev-parse HEAD)" == "e37f65a05f052989727063e34ad7777e26676f35" ]]
mkdir "$merchant_build"
cp "$merchant_source/pyproject.toml" "$merchant_build/"
cp -R "$merchant_source/src" "$merchant_build/"
find "$merchant_build" -type f -exec chmod 600 {} +
python -m pip wheel --no-build-isolation --no-index --no-deps --wheel-dir "$checkout_wheels" "$merchant_build"
verify "4a0aacc29c017a29d43e5ad01ae855ab4dd45d9e09198d76d69558467a741dd3" "$checkout_wheels/$merchant_wheel"

python "$fixture_path/build.py" "$checkout_wheels"
python -m pip install --no-index --no-deps "$checkout_wheels"/*.whl
python -m pip check
printf 'CHECKOUT_LEGACY_TRANSPORTS_V1_FILE=%s\n' "$checkout_wheels/legacy-deployment.json" >> "$GITHUB_ENV"
