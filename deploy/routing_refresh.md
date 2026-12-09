# VPN4US: native routing refresh (V34)

Use the existing RoscomVPN DEFAULT profile. No DNS, inbound, subscription URL or Xray changes are needed. Do not start a parallel routing scheduler in the bot.

3X-UI Subscription settings:
- Incy / Routing: enabled, https://raw.githubusercontent.com/hydraponique/roscomvpn-routing/refs/heads/main/INCY/DEFAULT.JSON
- Happ / Routing: enabled, https://raw.githubusercontent.com/hydraponique/roscomvpn-routing/refs/heads/main/HAPP/DEFAULT.JSON
- Subscription refresh: 24 hours; Incy geo refresh: 24 hours if supported by the installed version.
- Inspect existing settings first; do not overwrite a different profile blindly.

Run `python3 deploy/check_subscription_routing.py` interactively using your own test subscription. It makes HTTPS GET requests only, refuses redirects, never prints subscription contents or credentials, and compares Happ's delivered JSON with the current source. A difference may be caused by panel caching or normalization; inspect before modifying anything. This probe cannot confirm app-side scheduling or geo downloads; verify in both clients.

References: https://docs.sanaei.dev/docs/config/routing-profiles/ ; https://docs.incy.cc/autorouting/ ; https://docs.incy.cc/subscription-format/ ; https://www.happ.su/main/ru/dev-docs/app-management
