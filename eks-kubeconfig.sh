#!/usr/bin/env bash
# eks-kubeconfig.sh
# For every EKS cluster, adds three kubeconfig contexts:
#   1. <cluster-arn>                 standard AWS entry (public/private EKS endpoint)
#   2. tailscale-direct-<cluster>    raw TCP over Tailscale, EKS CA, host kubernetes-api-<cluster>.<tailnet>
#   3. tailscale-proxy-<cluster>     Tailscale terminates TLS, no CA, host <cluster>.<tailnet>
#
# Usage:  ./eks-kubeconfig.sh <tailnet-dns-name>
#         ./eks-kubeconfig.sh tail26bf6.ts.net
#
# Optional env vars:
#   KUBECONFIG=path       target kubeconfig. If unset, you are asked to confirm the default.
#   AWS_REGIONS="a b"     limit regions (default: all enabled regions)
#   AWS_PROFILE=...       standard AWS CLI profile selection

set -euo pipefail

if [[ $# -ne 1 || -z "${1:-}" ]]; then
  echo "Usage: $0 <tailnet-dns-name>   (e.g. tail26bf6.ts.net)" >&2
  exit 1
fi

TAILNET="${1#.}"
TAILNET="${TAILNET%.}"

# Naming (edit here if you want different names)
RAW_CTX_PREFIX="tailscale-direct-"                  # variant 2 context name prefix
RAW_HOST_PREFIX="kubernetes-api-"            # variant 2 host prefix
PROXY_CTX_PREFIX="tailscale-proxy-"          # variant 3 context name prefix
PROXY_HOST_PREFIX=""                         # variant 3 host prefix (none)

for bin in aws kubectl; do
  command -v "$bin" >/dev/null 2>&1 || { echo "Error: '$bin' not found in PATH" >&2; exit 1; }
done

# --- Kubeconfig target: confirm if not explicitly set ---
if [[ -z "${KUBECONFIG:-}" ]]; then
  DEFAULT_CFG="$HOME/.kube/config"
  if [[ ! -t 0 ]]; then
    echo "KUBECONFIG is not set and there is no terminal to confirm on." >&2
    echo "Set KUBECONFIG explicitly, or run interactively." >&2
    exit 1
  fi
  echo "KUBECONFIG is not set. This will modify your default kubeconfig:"
  echo "  $DEFAULT_CFG"
  read -r -p "Continue? [y/N] " answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) echo "Aborted."; exit 1 ;;
  esac
  export KUBECONFIG="$DEFAULT_CFG"
fi

# If several files are listed, write only to the first so aws and kubectl agree
export KUBECONFIG="${KUBECONFIG%%:*}"
mkdir -p "$(dirname "$KUBECONFIG")"
echo "Using kubeconfig: $KUBECONFIG"

PREV_CTX="$(kubectl config current-context 2>/dev/null || true)"

CA_FILE="$(mktemp)"
trap 'rm -f "$CA_FILE"' EXIT

if [[ -n "${AWS_REGIONS:-}" ]]; then
  REGIONS="$AWS_REGIONS"
else
  REGIONS="$(aws ec2 describe-regions --query 'Regions[].RegionName' --output text)"
fi

count=0
for region in $REGIONS; do
  clusters="$(aws eks list-clusters --region "$region" --query 'clusters[]' --output text 2>/dev/null | tr '\t' '\n' || true)"
  [[ -z "$clusters" ]] && continue

  while IFS= read -r name; do
    [[ -z "$name" ]] && continue
    echo "==> ${name} (${region})"

    # 1. Standard context (named after the cluster ARN)
    aws eks update-kubeconfig --name "$name" --region "$region" >/dev/null

    info="$(aws eks describe-cluster --name "$name" --region "$region" \
      --query 'cluster.[arn,endpoint,certificateAuthority.data]' --output text)"
    read -r arn endpoint ca_data <<<"$info"
    eks_host="${endpoint#https://}"

    # 2. Tailscale, raw TCP: same EKS CA, EKS hostname used for TLS verification
    if [[ -n "$ca_data" && "$ca_data" != "None" ]]; then
      raw_name="${RAW_CTX_PREFIX}${name}"
      raw_host="${RAW_HOST_PREFIX}${name}.${TAILNET}"

      printf '%s' "$ca_data" | base64 --decode > "$CA_FILE"
      kubectl config delete-cluster "$raw_name" >/dev/null 2>&1 || true
      kubectl config set-cluster "$raw_name" \
        --server="https://${raw_host}" \
        --certificate-authority="$CA_FILE" \
        --embed-certs=true \
        --tls-server-name="$eks_host" >/dev/null
      kubectl config set-context "$raw_name" --cluster="$raw_name" --user="$arn" >/dev/null
      echo "    ${raw_name} -> https://${raw_host}"
    else
      echo "    skipping ${RAW_CTX_PREFIX}${name}: cluster has no CA data yet" >&2
    fi

    # 3. Tailscale, TLS terminated by Tailscale: no CA, no tls-server-name
    proxy_name="${PROXY_CTX_PREFIX}${name}"
    proxy_host="${PROXY_HOST_PREFIX}${name}.${TAILNET}"

    kubectl config delete-cluster "$proxy_name" >/dev/null 2>&1 || true
    kubectl config set-cluster "$proxy_name" \
      --server="https://${proxy_host}" >/dev/null
    kubectl config set-context "$proxy_name" --cluster="$proxy_name" --user="$arn" >/dev/null
    echo "    ${proxy_name} -> https://${proxy_host}"

    count=$((count + 1))
  done <<<"$clusters"
done

# Put the user back on the context they had before
if [[ -n "$PREV_CTX" ]]; then
  kubectl config use-context "$PREV_CTX" >/dev/null
fi

echo
echo "Done: ${count} cluster(s) configured in ${KUBECONFIG}."
kubectl config get-contexts