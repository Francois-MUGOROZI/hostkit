# shellcheck shell=bash
#
# Sourced by rebuild.sh, operator-check.sh, fetch-logs.sh and
# check-backup-access.sh: a server's backup access from the operator's secrets
# file (outside any repository; layout in docs/secrets.env.example), one section
# per server, named after its backup host in capitals with - and . as _:
#   <HOST>_BACKUP_REPOSITORY  _BACKUP_REGION  _BACKUP_KEY_ID  _BACKUP_KEY
#   <HOST>_BACKUP_RESTIC_PASSWORD
# backup_access_from_env <file> <backup host> sets repo, region, key_id,
# key_secret and restic_pw from what is there; it returns 1 unless all five
# are. Values may be in single or double quotes. Nothing is printed.

backup_access_from_env() {
  local file="$1" prefix line name value
  prefix="$(tr 'a-z.-' 'A-Z__' <<<"$2")_BACKUP_"
  repo="" region="" key_id="" key_secret="" restic_pw=""
  [ -f "$file" ] || return 1
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in "$prefix"*=*) ;; *) continue ;; esac
    name="${line%%=*}"; value="${line#*=}"
    case "$value" in \'*\'|\"*\") value="${value:1:${#value}-2}" ;; esac
    case "${name#"$prefix"}" in
      REPOSITORY) repo="$value" ;;
      REGION) region="$value" ;;
      KEY_ID) key_id="$value" ;;
      KEY) key_secret="$value" ;;
      RESTIC_PASSWORD) restic_pw="$value" ;;
    esac
  done <"$file"
  [ -n "$repo" ] && [ -n "$region" ] && [ -n "$key_id" ] && [ -n "$key_secret" ] && [ -n "$restic_pw" ]
}
