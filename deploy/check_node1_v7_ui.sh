#!/usr/bin/env bash
# Read-only with respect to live bot, database and services. Offline V7 regression.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
APP_REV=70b1d3bd2a81252135dd3767cc0a9f0ca60896b7
HELPER_REV=a62b2d4eaeab140987361cfb6b6895bf803f57c2
BASE=d7713b8b077ed52b3eb3942acf0f0d6cb7317b04
PYTHON=/opt/vpn4us-test/venv/bin/python
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
for ref in "$APP_REV" "$HELPER_REV" "$BASE"; do git -C "$REPO" cat-file -e "$ref^{commit}"; done
git -C "$REPO" merge-base --is-ancestor "$BASE" "$APP_REV"
git -C "$REPO" diff --check "$BASE" "$APP_REV"
T=$(mktemp -d /root/vpn4us-v7-check.XXXXXXXX)
trap 'rm -rf -- "$T"' EXIT
mkdir -p "$T/app" "$T/helper" "$T/data-app" "$T/data-helper"
git -C "$REPO" archive "$APP_REV" | tar -x --no-same-owner -C "$T/app"
git -C "$REPO" archive "$HELPER_REV" | tar -x --no-same-owner -C "$T/helper"
echo "=== APPLICATION OFFLINE REGRESSIONS ==="
(
  cd "$T/app"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$T" VPN4US_DATA_DIR="$T/data-app" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 "$PYTHON" -m unittest -v \
    test_date_display test_release_watch_history test_release_control_client test_release_check \
    test_callback_navigation test_admin_form_navigation test_persistent_navigation test_expiry_reminders \
    test_renewal_checkout test_admin_user_list test_dashboard_metrics test_payment_admin_view \
    test_subscription_renewal test_deposit_form_navigation test_promo_form_navigation \
    test_referral_accrual test_promo_archive
  "$PYTHON" -m py_compile date_display.py update_notice_ui.py release_watch.py \
    callback_navigation.py handlers/admin.py handlers/profile.py keyboards/keyboards.py \
    notification_manager.py referral_screen.py automation.py bot.py admin_form_navigation.py \
    form_navigation.py admin_modules/users.py admin_modules/promocodes.py \
    admin_modules/dashboard.py admin_modules/analytics.py
)
echo "=== INDEPENDENT NOTIFICATION OFFLINE REGRESSIONS ==="
(
  cd "$T/helper"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$T" VPN4US_DATA_DIR="$T/data-helper" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 "$PYTHON" -m unittest -v \
    test_release_completion test_release_download test_release_control test_release_engine test_signed_release
  "$PYTHON" -m py_compile release_completion_notify.py
)
echo "=== V7 OFFLINE CHECKS PASSED; NO LIVE CHANGES ==="
echo "App: $APP_REV"
echo "Independent notification helper: $HELPER_REV"
