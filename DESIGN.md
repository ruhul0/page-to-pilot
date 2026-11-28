# Beyond the Pages Studio

An owner-operated production console for adapting books into animated episodes.

## References used

- [UI/UX Pro Max](https://github.com/nextlevelbuilder/ui-ux-pro-max-skill): accessible interaction, focus, forms, mobile layout.
- [awesome-design-md](https://github.com/VoltAgent/awesome-design-md): Raycast surface hierarchy and Resend's editorial restraint.
- [taste-skill](https://github.com/Leonxlnx/taste-skill): real product material, plain copy, consistent edges, deliberate typography and browser inspection.

The application uses workspace navigation, not a promotional landing page. A persistent sidebar,
media previews, forms and independently navigable views take priority over marketing-specific
requirements for a full-screen hero, symmetric page margins, promotional effects or one section per screen.
No third-party code, logos, marketing text or reference screenshots were copied into the product.

## Visual system

- Canvas `#0b0e14`; sidebar `#0e1118`; panel `#12161f`; raised surface `#191e29`.
- Primary text `#f2f3f5`; secondary `#a4adbd`; subdued metadata `#8b96aa`.
- Accent `#f6b45b`, with dark text; green, red and blue communicate labeled states.
- System sans-serif for controls; serif book covers and the original `b.` brand mark.
- 12px panels, 7px buttons, 1px borders, consistent 4/8px spacing increments.
- Sidebar is 240px on desktop. Below 800px, navigation becomes a hidden menu.
- At small widths, media and forms stack. Controls remain keyboard accessible.
- Reduced-motion preferences disable decorative transitions; polling preserves form and keyboard focus.

## Product rules

Every button must map to a real action. Pending actions have visible results in Activity.
The web container writes the Studio inbox, account database and encrypted connection/configuration
store. The host worker owns production and provider CLI changes. Rejecting or accepting a cut never creates publishing deliveries.
Deletion requires exact confirmation and refuses approved or active deliveries.
AI-written instruction changes are proposals until the owner applies them.

## Validation

Desktop and mobile screenshots were inspected. Backend tests exercise authentication, persistent
throttles, CSRF, uploads, media ranges, deletion, model selection and the audit gate. The generic
Taste marketing gate also reported landing-page conventions that do not apply to this console;
it is not recorded as a pass. Its standalone layout checker crashed on this application. Actual
issues found during checking (small-screen placeholder text and automatic refresh focus) were fixed.

The administration expansion passed real HTTPS browser flows for user creation, skill editing, role
assignment and pipeline drafts. All six administration views were checked at 1440, 390 and 320 px
without horizontal overflow or console exceptions. Login uses labeled username/password fields.
