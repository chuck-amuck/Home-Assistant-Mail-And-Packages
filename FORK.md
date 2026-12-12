# About this fork

This is a fork of [moralmunky/Home-Assistant-Mail-And-Packages](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages),
based on its 0.6.11 release. The `slag` branch adds:

- **Order details** (`order_details` on the `_packages` and `_delivered` sensors): for each tracking number, the
  sender, order number, order and tracking links, the carrier's number and the first item, from the emails that
  mention it.
- **Store orders** (`store_orders` on `sensor.mail_packages_in_transit`): orders that stores' "has shipped" emails
  announce, and UPS's, FedEx's and eBay's notices from before the day of delivery. eBay gives no tracking number, so
  an eBay order is joined to a package its carrier announced when eBay names that carrier, the package comes from no
  store's order, the two shipped within a day of each other, and neither has another that fits.
- **Who brings it**: UPS Ground Saver, SurePost and Mail Innovations packages get `delivered_by: USPS`.
- Order numbers read from the body, tracking numbers whose format names the carrier, and the original sender of
  an email forwarded by hand.

Releases are named `0.6.11-slag.N`. They carry `mail_and_packages.zip`, built as the upstream release workflow builds
it, so HACS installs this repository as a custom repository. The `master` branch follows upstream.

To take in a new upstream release, merge its tag into `slag`, run `uv run pytest`, `ruff check .` and
`mypy custom_components/mail_and_packages/`, and publish a new release.
