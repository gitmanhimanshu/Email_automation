#!/usr/bin/env bash
# Setu on Oracle Cloud: run this in OCI Cloud Shell (the ">_" icon in the console).
#
# What it does, asking before each step that changes anything:
#   1. Lists your existing instances and lets you delete one (you must type its name).
#   2. Finds your VCN "setu_vcn" and adds what it is missing: an internet gateway,
#      a route to it, a security list that opens ports 22, 80 and 443, and a PUBLIC subnet.
#   3. Launches an Always Free Ubuntu 24.04 ARM server (VM.Standard.A1.Flex, 2 OCPU / 12 GB),
#      retrying across availability domains if Oracle reports "out of capacity".
#   4. Prints the public IP and the ssh command.
#
# It never touches anything it did not create, except the instance you choose to delete.
set -uo pipefail

VCN_NAME="${VCN_NAME:-setu_vcn}"
SERVER_NAME="${SERVER_NAME:-setu-server}"
SHAPE="${SHAPE:-VM.Standard.A1.Flex}"   # or VM.Standard.E2.1.Micro (1 GB AMD, Always Free) as a fallback
OCPUS="${OCPUS:-2}"                      # Always Free ARM allowance is 2 OCPU / 12 GB in total
MEMORY_GB="${MEMORY_GB:-12}"             # ask for less (OCPUS=1 MEMORY_GB=6) when Oracle has no spare capacity
BOOT_GB=50
SUBNET_CIDR=""          # picked below: the first free /24 inside the VCN
MAX_TRIES="${MAX_TRIES:-40}"   # capacity retries, one minute apart

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { printf '\n\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
ask()  { local reply; read -r -p "$1 [y/N] " reply; [[ "$reply" =~ ^[Yy]$ ]]; }

command -v oci >/dev/null || fail "oci CLI not found. Run this inside Oracle Cloud Shell."
command -v jq  >/dev/null || fail "jq not found. Run this inside Oracle Cloud Shell."

COMP="${OCI_TENANCY:-}"
[[ -n "$COMP" ]] || read -r -p "Compartment OCID (your root/tenancy OCID): " COMP
[[ -n "$COMP" ]] || fail "No compartment OCID."
say "Region: ${OCI_REGION:-unknown}   Compartment: ${COMP:0:30}..."

# ---------------------------------------------------------------- 1. old instance
say "Step 1: existing instances"
mapfile -t ROWS < <(oci compute instance list -c "$COMP" --all 2>/dev/null \
  | jq -r '.data[]? | select(.["lifecycle-state"] != "TERMINATED" and .["lifecycle-state"] != "TERMINATING")
           | [.id, .["display-name"], .["lifecycle-state"], .shape] | @tsv')
if ((${#ROWS[@]} == 0)); then
  echo "No instances found."
else
  i=1
  for row in "${ROWS[@]}"; do
    IFS=$'\t' read -r id name state shape <<<"$row"
    echo "  $i) $name   [$state]   $shape"
    i=$((i + 1))
  done
  read -r -p "Number of the instance to DELETE (Enter to keep all): " pick
  if [[ "$pick" =~ ^[0-9]+$ ]] && ((pick >= 1 && pick <= ${#ROWS[@]})); then
    IFS=$'\t' read -r DEL_ID DEL_NAME _ _ <<<"${ROWS[pick-1]}"
    echo "This permanently deletes the instance \"$DEL_NAME\" AND its boot disk."
    read -r -p "Type the instance name to confirm: " typed
    if [[ "$typed" == "$DEL_NAME" ]]; then
      oci compute instance terminate --instance-id "$DEL_ID" --preserve-boot-volume false \
        --force --wait-for-state TERMINATED >/dev/null && echo "Deleted $DEL_NAME." || fail "Could not delete $DEL_NAME."
    else
      echo "Name did not match, nothing deleted."
    fi
  fi
fi

# First 10.0.N.0/24 that does not overlap any subnet already in the VCN.
pick_cidr() {
  local used
  used=$(oci network subnet list -c "$COMP" --vcn-id "$VCN_ID" --all 2>/dev/null \
    | jq -r '.data[]? | select(.["lifecycle-state"] != "TERMINATED") | .["cidr-block"]' | tr '\n' ' ')
  python3 - "$used" <<'PY'
import sys, ipaddress
used = [ipaddress.ip_network(c) for c in sys.argv[1].split() if c]
for i in range(256):
    cand = ipaddress.ip_network(f"10.0.{i}.0/24")
    if not any(cand.overlaps(u) for u in used):
        print(cand)
        break
PY
}

# ---------------------------------------------------------------- 2. network
say "Step 2: network in $VCN_NAME"
VCN_ID=$(oci network vcn list -c "$COMP" --display-name "$VCN_NAME" --lifecycle-state AVAILABLE | jq -r '.data[0].id // empty')
[[ -n "$VCN_ID" ]] || fail "VCN \"$VCN_NAME\" not found in this region/compartment."

IGW_ID=$(oci network internet-gateway list -c "$COMP" --vcn-id "$VCN_ID" --lifecycle-state AVAILABLE | jq -r '.data[0].id // empty')
RT_ID=$(oci network route-table list -c "$COMP" --vcn-id "$VCN_ID" --display-name setu-rt --lifecycle-state AVAILABLE | jq -r '.data[0].id // empty')
SL_ID=$(oci network security-list list -c "$COMP" --vcn-id "$VCN_ID" --display-name setu-sl --lifecycle-state AVAILABLE | jq -r '.data[0].id // empty')
SUBNET_ID=$(oci network subnet list -c "$COMP" --vcn-id "$VCN_ID" --display-name setu-public-subnet --lifecycle-state AVAILABLE | jq -r '.data[0].id // empty')

if [[ -z "$SUBNET_ID" ]]; then
  SUBNET_CIDR=$(pick_cidr)
  [[ -n "$SUBNET_CIDR" ]] || fail "Could not find a free /24 inside the VCN."
fi
state() { if [[ -n "$1" ]]; then echo "exists (reused)"; else echo "$2"; fi; }
echo "Plan:"
echo "  internet gateway : $(state "$IGW_ID" "will create setu-igw")"
echo "  route table      : $(state "$RT_ID" "will create setu-rt (0.0.0.0/0 -> gateway)")"
echo "  security list    : $(state "$SL_ID" "will create setu-sl (open: 22, 80, 443)")"
echo "  public subnet    : $(state "$SUBNET_ID" "will create setu-public-subnet $SUBNET_CIDR")"
if [[ "$SHAPE" == "VM.Standard.A1.Flex" ]]; then SIZE="$OCPUS OCPU / $MEMORY_GB GB"; else SIZE="fixed size"; fi
echo "  server           : $SERVER_NAME, $SHAPE, $SIZE, Ubuntu (Always Free)"
ask "Go ahead and create these?" || fail "Stopped. Nothing created."

if [[ -z "$IGW_ID" ]]; then
  IGW_ID=$(oci network internet-gateway create -c "$COMP" --vcn-id "$VCN_ID" --is-enabled true \
    --display-name setu-igw --wait-for-state AVAILABLE | jq -r '.data.id // empty')
  [[ -n "$IGW_ID" ]] || fail "Could not create the internet gateway."
  echo "created internet gateway"
fi

if [[ -z "$RT_ID" ]]; then
  RULES=$(jq -nc --arg id "$IGW_ID" '[{destination:"0.0.0.0/0",destinationType:"CIDR_BLOCK",networkEntityId:$id}]')
  RT_ID=$(oci network route-table create -c "$COMP" --vcn-id "$VCN_ID" --display-name setu-rt \
    --route-rules "$RULES" --wait-for-state AVAILABLE | jq -r '.data.id // empty')
  [[ -n "$RT_ID" ]] || fail "Could not create the route table."
  echo "created route table"
fi

if [[ -z "$SL_ID" ]]; then
  INGRESS='[
    {"source":"0.0.0.0/0","protocol":"6","isStateless":false,"tcpOptions":{"destinationPortRange":{"min":22,"max":22}}},
    {"source":"0.0.0.0/0","protocol":"6","isStateless":false,"tcpOptions":{"destinationPortRange":{"min":80,"max":80}}},
    {"source":"0.0.0.0/0","protocol":"6","isStateless":false,"tcpOptions":{"destinationPortRange":{"min":443,"max":443}}},
    {"source":"0.0.0.0/0","protocol":"1","isStateless":false,"icmpOptions":{"type":3,"code":4}}
  ]'
  EGRESS='[{"destination":"0.0.0.0/0","protocol":"all","isStateless":false}]'
  SL_ID=$(oci network security-list create -c "$COMP" --vcn-id "$VCN_ID" --display-name setu-sl \
    --ingress-security-rules "$INGRESS" --egress-security-rules "$EGRESS" --wait-for-state AVAILABLE | jq -r '.data.id // empty')
  [[ -n "$SL_ID" ]] || fail "Could not create the security list."
  echo "created security list"
fi

if [[ -z "$SUBNET_ID" ]]; then
  SUBNET_ID=$(oci network subnet create -c "$COMP" --vcn-id "$VCN_ID" --display-name setu-public-subnet \
    --cidr-block "$SUBNET_CIDR" --prohibit-public-ip-on-vnic false --route-table-id "$RT_ID" \
    --security-list-ids "[\"$SL_ID\"]" --wait-for-state AVAILABLE | jq -r '.data.id // empty')
  [[ -n "$SUBNET_ID" ]] || fail "Could not create the subnet in $SUBNET_CIDR (see the error above)."
  echo "created public subnet"
fi

# ---------------------------------------------------------------- 3. server
say "Step 3: the server"
echo "On your PC, make a key if you have none:   ssh-keygen -t ed25519 -f \$env:USERPROFILE\\.ssh\\oracle"
echo "then show it with:                         Get-Content \$env:USERPROFILE\\.ssh\\oracle.pub"
read -r -p "Paste your SSH PUBLIC key (one line starting with ssh-): " PUBKEY
[[ "$PUBKEY" == ssh-* ]] || fail "That does not look like a public key. Never paste the private one."
printf '%s\n' "$PUBKEY" > "$HOME/setu_pub.key"

IMG=""
for ver in 24.04 22.04; do
  IMG=$(oci compute image list -c "$COMP" --operating-system "Canonical Ubuntu" --operating-system-version "$ver" \
    --shape "$SHAPE" --sort-by TIMECREATED --sort-order DESC --limit 1 | jq -r '.data[0].id // empty')
  [[ -n "$IMG" ]] && { echo "image: Ubuntu $ver (ARM)"; break; }
done
[[ -n "$IMG" ]] || fail "No Ubuntu ARM image found for this region."

mapfile -t ADS < <(oci iam availability-domain list -c "$COMP" | jq -r '.data[].name')
((${#ADS[@]})) || fail "No availability domains found."

CFG_ARGS=()
if [[ "$SHAPE" == "VM.Standard.A1.Flex" ]]; then
  CFG_ARGS=(--shape-config "$(jq -nc --argjson o "$OCPUS" --argjson m "$MEMORY_GB" '{ocpus:$o,memoryInGBs:$m}')")
fi
INSTANCE_ID=""
try=0
while [[ -z "$INSTANCE_ID" && $try -lt $MAX_TRIES ]]; do
  try=$((try + 1))
  for AD in "${ADS[@]}"; do
    out=$(oci compute instance launch --availability-domain "$AD" --compartment-id "$COMP" \
      --shape "$SHAPE" ${CFG_ARGS[@]+"${CFG_ARGS[@]}"} --image-id "$IMG" --subnet-id "$SUBNET_ID" \
      --assign-public-ip true --display-name "$SERVER_NAME" --boot-volume-size-in-gbs "$BOOT_GB" \
      --ssh-authorized-keys-file "$HOME/setu_pub.key" --wait-for-state RUNNING 2>"$HOME/oci_launch.err")
    if [[ $? -eq 0 ]]; then
      INSTANCE_ID=$(jq -r '.data.id // empty' <<<"$out")
      break
    fi
    if grep -qiE "out of (host )?capacity|OutOfHostCapacity" "$HOME/oci_launch.err"; then
      echo "attempt $try: no capacity in $AD"
    else
      cat "$HOME/oci_launch.err"
      fail "Launch failed for a reason other than capacity (see above)."
    fi
  done
  if [[ -z "$INSTANCE_ID" && $try -lt $MAX_TRIES ]]; then
    echo "retrying in 60s (attempt $try of $MAX_TRIES)..."
    sleep 60
  fi
done
[[ -n "$INSTANCE_ID" ]] || fail "Oracle had no free ARM capacity after $MAX_TRIES attempts. Run this script again later, or try another time of day."

# ---------------------------------------------------------------- 4. result
PUBLIC_IP=$(oci compute instance list-vnics --instance-id "$INSTANCE_ID" | jq -r '.data[0]["public-ip"] // empty')
say "Done."
echo "Server  : $SERVER_NAME"
echo "Public IP: ${PUBLIC_IP:-not shown yet (see the instance page)}"
echo
echo "From your PC (PowerShell):"
echo "  ssh -i \$env:USERPROFILE\\.ssh\\oracle ubuntu@${PUBLIC_IP:-YOUR_IP}"
