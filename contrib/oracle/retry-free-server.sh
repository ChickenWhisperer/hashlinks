#!/usr/bin/env bash
# Keeps asking Oracle Cloud for an Always Free server until it gets one.
#
# Oracle often has no free capacity left. This script tries every
# availability domain with the free Ampere shape, then the free AMD shape,
# waits, and tries again, until one launch succeeds. It then gives the
# server a reserved public address and prints how to log in.
#
# It only ever asks for Always Free shapes. Run it from `nix-shell` in this
# folder after `oci setup config` (see RUNNING-A-NODE.md). Ctrl-C stops it;
# running it again picks up where it left off.
#
# Settings (environment variables):
#   SSH_KEY       public key to put on the server (default ~/.ssh/id_ed25519.pub)
#   COMPARTMENT   compartment OCID (default: your tenancy, from ~/.oci/config)
#   OCI_PROFILE   profile in ~/.oci/config (default DEFAULT)
#   NAME          server name (default hashlinks-node); a new name makes a second server
#   VCN_NAME      network to put it in (default hashlinks-node-vcn, made if missing)
#   WAIT          seconds between rounds (default 300)
#   OCPUS, MEMORY Ampere size, within the free 4 OCPUs and 24 GB (default 1 and 6)

set -euo pipefail

NAME=${NAME:-hashlinks-node}
WAIT=${WAIT:-300}
OCPUS=${OCPUS:-1}
MEMORY=${MEMORY:-6}
OCI_PROFILE=${OCI_PROFILE:-DEFAULT}
SSH_KEY=${SSH_KEY:-$HOME/.ssh/id_ed25519.pub}
PORT=4747
VCN_NAME=${VCN_NAME:-hashlinks-node-vcn}  # every server shares one network; the free tier allows few

say() { printf '%s %s\n' "$(date '+%H:%M:%S')" "$*"; }
die() { say "$*" >&2; exit 1; }

command -v oci >/dev/null || die "oci not found. Run this from nix-shell in contrib/oracle."
command -v jq >/dev/null || die "jq not found. Run this from nix-shell in contrib/oracle."
[ -r "$SSH_KEY" ] || die "No public key at $SSH_KEY. Set SSH_KEY=/path/to/key.pub."

oci() { command oci --profile "$OCI_PROFILE" "$@"; }

# Oracle sometimes answers a request with a passing error, especially in the
# first minutes after a new API key is added ("NotAuthenticated"). Runs an
# oci command that is safe to repeat, trying again a few times on those.
TRANSIENT='NotAuthenticated|TooManyRequests|InternalServerError|ServiceUnavailable|timed out|Connection'
retry() {
  local out n
  for n in 1 2 3 4 5 6 7 8; do
    if out=$(oci "$@" 2>&1); then
      printf '%s\n' "$out" | grep -v '^Action completed' || true
      return 0
    fi
    if ! printf '%s' "$out" | grep -qE "$TRANSIENT"; then
      printf '%s\n' "$out" >&2
      return 1
    fi
    sleep $((n * ${RETRY_SLEEP:-10}))
  done
  printf '%s\n' "$out" >&2
  return 1
}

# Waits until `oci network KIND get` reports AVAILABLE.
wait_available() {
  local kind=$1 flag=$2 id=$3 state _
  for _ in $(seq 60); do
    state=$(retry network "$kind" get "$flag" "$id" --query 'data."lifecycle-state"' --raw-output || true)
    [ "$state" = AVAILABLE ] && return 0
    sleep 5
  done
  die "$kind $id didn't become available. Run the script again."
}

if [ -z "${COMPARTMENT:-}" ]; then
  COMPARTMENT=$(awk -v p="[$OCI_PROFILE]" '
    $0 == p { inside = 1; next }
    /^\[/ { inside = 0 }
    inside && /^tenancy *=/ { sub(/^tenancy *= */, ""); print; exit }
  ' "${OCI_CLI_CONFIG_FILE:-$HOME/.oci/config}")
  [ -n "$COMPARTMENT" ] || die "Couldn't read your tenancy from ~/.oci/config. Run 'oci setup config' first."
fi

# --- Network: a VCN with an internet gateway, a public subnet, ports 22 and 4747 open.

network() {
  local vcn igw rt sl subnet
  vcn=$(retry network vcn list --compartment-id "$COMPARTMENT" --display-name "$VCN_NAME" \
          --lifecycle-state AVAILABLE --query 'data[0].id' --raw-output) \
    || die "Couldn't list your networks (error above)."
  if [ -z "$vcn" ] || [ "$vcn" = null ]; then
    say "Creating network $VCN_NAME"
    vcn=$(oci network vcn create --compartment-id "$COMPARTMENT" --display-name "$VCN_NAME" \
            --cidr-block 10.0.0.0/16 --dns-label hashlinks \
            --query 'data.id' --raw-output)
  fi
  wait_available vcn --vcn-id "$vcn"

  igw=$(retry network internet-gateway list --compartment-id "$COMPARTMENT" --vcn-id "$vcn" \
          --query 'data[0].id' --raw-output) || die "Couldn't list internet gateways (error above)."
  if [ -z "$igw" ] || [ "$igw" = null ]; then
    say "Adding an internet gateway"
    igw=$(oci network internet-gateway create --compartment-id "$COMPARTMENT" --vcn-id "$vcn" \
            --is-enabled true --display-name "$NAME-igw" \
            --query 'data.id' --raw-output)
  fi
  wait_available internet-gateway --ig-id "$igw"

  rt=$(retry network vcn get --vcn-id "$vcn" --query 'data."default-route-table-id"' --raw-output)
  retry network route-table update --rt-id "$rt" --force \
    --route-rules "[{\"destination\":\"0.0.0.0/0\",\"destinationType\":\"CIDR_BLOCK\",\"networkEntityId\":\"$igw\"}]" \
    >/dev/null

  sl=$(retry network vcn get --vcn-id "$vcn" --query 'data."default-security-list-id"' --raw-output)
  retry network security-list update --security-list-id "$sl" --force \
    --egress-security-rules '[{"destination":"0.0.0.0/0","protocol":"all","isStateless":false}]' \
    --ingress-security-rules "[
      {\"source\":\"0.0.0.0/0\",\"protocol\":\"6\",\"isStateless\":false,\"tcpOptions\":{\"destinationPortRange\":{\"min\":22,\"max\":22}}},
      {\"source\":\"0.0.0.0/0\",\"protocol\":\"6\",\"isStateless\":false,\"tcpOptions\":{\"destinationPortRange\":{\"min\":$PORT,\"max\":$PORT}}},
      {\"source\":\"0.0.0.0/0\",\"protocol\":\"1\",\"isStateless\":false,\"icmpOptions\":{\"type\":3,\"code\":4}}
    ]" >/dev/null

  subnet=$(retry network subnet list --compartment-id "$COMPARTMENT" --vcn-id "$vcn" \
             --query 'data[0].id' --raw-output) || die "Couldn't list subnets (error above)."
  if [ -z "$subnet" ] || [ "$subnet" = null ]; then
    say "Adding a public subnet"
    subnet=$(oci network subnet create --compartment-id "$COMPARTMENT" --vcn-id "$vcn" \
               --cidr-block 10.0.0.0/24 --display-name "$NAME-subnet" --dns-label public \
               --query 'data.id' --raw-output)
  fi
  wait_available subnet --subnet-id "$subnet"
  SUBNET=$subnet
}

# --- Launch attempts.

image_for() {  # newest Canonical Ubuntu 24.04 (not Minimal) that runs on shape $1
  retry compute image list --compartment-id "$COMPARTMENT" \
    --operating-system "Canonical Ubuntu" --operating-system-version "24.04" \
    --shape "$1" --sort-by TIMECREATED --sort-order DESC --all \
    --query 'data[0].id' --raw-output
}

existing_instance() {
  retry compute instance list --compartment-id "$COMPARTMENT" --display-name "$NAME" --all \
    --query 'data[?"lifecycle-state"!=`TERMINATED` && "lifecycle-state"!=`TERMINATING`] | [0].id' \
    --raw-output || die "Couldn't list your servers (error above)."
}

USER_DATA=$(mktemp)
trap 'rm -f "$USER_DATA"' EXIT
cat >"$USER_DATA" <<CLOUDINIT
#cloud-config
runcmd:
  - iptables -I INPUT -p tcp --dport $PORT -j ACCEPT
  - netfilter-persistent save
CLOUDINIT

# Tries one launch. Prints the instance id on success.
# Returns 0 on success, 1 when Oracle is out of capacity (try the next one),
# 2 when asked to slow down, 4 on a passing error, and 3 on any other
# error (printed).
try_launch() {
  local ad=$1 shape=$2 image=$3 out
  local extra=()
  if [ "$shape" = VM.Standard.A1.Flex ]; then
    extra=(--shape-config "{\"ocpus\":$OCPUS,\"memoryInGBs\":$MEMORY}")
  fi
  if out=$(oci compute instance launch --compartment-id "$COMPARTMENT" \
             --availability-domain "$ad" --shape "$shape" "${extra[@]}" \
             --image-id "$image" --subnet-id "$SUBNET" --assign-public-ip false \
             --display-name "$NAME" --hostname-label "$NAME" \
             --ssh-authorized-keys-file "$SSH_KEY" --user-data-file "$USER_DATA" \
             --query 'data.id' --raw-output 2>&1); then
    printf '%s\n' "$out" | tail -n 1
    return 0
  fi
  case $out in
    *"Out of host capacity"*|*"out of capacity"*|*"Out of capacity"*) return 1 ;;
    *TooManyRequests*|*"Too many requests"*) return 2 ;;
    *NotAuthenticated*|*InternalServerError*|*ServiceUnavailable*|*"timed out"*) return 4 ;;
    *LimitExceeded*) say "Oracle says you're at a free-tier limit for $shape in $ad" >&2; return 1 ;;
  esac
  printf '%s\n' "$out" >&2
  return 3
}

finish() {
  local id=$1 vnic pip addr state
  say "Waiting for $NAME to start"
  for _ in $(seq 80); do
    state=$(retry compute instance get --instance-id "$id" \
              --query 'data."lifecycle-state"' --raw-output 2>/dev/null || true)
    [ "$state" = RUNNING ] && break
    sleep 15
  done
  vnic=$(retry compute vnic-attachment list --compartment-id "$COMPARTMENT" --instance-id "$id" \
           --query 'data[0]."vnic-id"' --raw-output)
  pip=$(retry network private-ip list --vnic-id "$vnic" --query 'data[0].id' --raw-output)
  addr=$(oci network public-ip get --private-ip-id "$pip" --query 'data."ip-address"' \
           --raw-output 2>/dev/null || true)
  if [ -z "$addr" ] || [ "$addr" = null ]; then
    addr=$(oci network public-ip create --compartment-id "$COMPARTMENT" --lifetime RESERVED \
             --private-ip-id "$pip" --display-name "$NAME-ip" \
             --query 'data."ip-address"' --raw-output 2>/dev/null) \
      || true
  fi
  if [ -z "$addr" ] || [ "$addr" = null ]; then
    # The free tier allows only one reserved address. An ephemeral one is
    # also free and stays with the server until the server is deleted.
    say "Couldn't reserve an address (the free tier allows one), so using an ephemeral one"
    addr=$(oci network public-ip create --compartment-id "$COMPARTMENT" --lifetime EPHEMERAL \
             --private-ip-id "$pip" --display-name "$NAME-ip" \
             --query 'data."ip-address"' --raw-output) \
      || die "The server is running, but giving it a public address failed (error above)."
  fi
  say "Done. $NAME is at $addr"
  echo
  echo "  Log in:   ssh ubuntu@$addr"
  echo "  Then follow step 5 of RUNNING-A-NODE.md (port 4747 is already open)."
  command -v notify-send >/dev/null && notify-send "hashlinks" "Oracle server ready at $addr" || true
}

say "Checking the network"
network

id=$(existing_instance)
if [ -n "$id" ] && [ "$id" != null ]; then
  say "$NAME already exists"
  finish "$id"
  exit 0
fi

mapfile -t ADS < <(retry iam availability-domain list --compartment-id "$COMPARTMENT" \
                     --query 'data[].name' --raw-output | jq -r '.[]')
[ "${#ADS[@]}" -gt 0 ] || die "Couldn't list availability domains."

declare -A IMAGE
for shape in VM.Standard.A1.Flex VM.Standard.E2.1.Micro; do
  IMAGE[$shape]=$(image_for "$shape")
  [ -n "${IMAGE[$shape]}" ] && [ "${IMAGE[$shape]}" != null ] \
    || die "No Ubuntu 24.04 image found for $shape."
done

say "Asking Oracle for a free server in ${#ADS[@]} zone(s). Quiet until each round ends."
round=0
hiccups=0
while :; do
  round=$((round + 1))
  for shape in VM.Standard.A1.Flex VM.Standard.E2.1.Micro; do
    for ad in "${ADS[@]}"; do
      set +e
      id=$(try_launch "$ad" "$shape" "${IMAGE[$shape]}")
      status=$?
      set -e
      if [ "$status" = 4 ]; then
        hiccups=$((hiccups + 1))
        [ "$hiccups" -lt 20 ] || die "Oracle keeps refusing the API key (NotAuthenticated). Check it's added under My profile, API keys."
        sleep ${HICCUP_SLEEP:-30}
        continue
      fi
      hiccups=0
      if [ "$status" = 0 ]; then
        say "Got one!"
        finish "$id"
        exit 0
      elif [ "$status" = 2 ]; then
        say "Oracle asked to slow down; waiting a bit longer"
        sleep 60
      elif [ "$status" = 3 ]; then
        die "Oracle refused the launch for another reason (above), so I stopped."
      fi
    done
  done
  say "Round $round: no free capacity yet. Trying again in $WAIT seconds."
  sleep "$WAIT"
done
