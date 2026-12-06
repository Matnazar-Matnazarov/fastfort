# Roadmap

Where FastFort goes after 1.1, and why each thing is on the list.

This is a working document, not a promise. It is ordered by what unblocks real
projects first, and every entry is checked against the five constraints that
actually govern what can land here: no Node.js, progressive enhancement with
JavaScript off, a strict CSP with no inline scripts, a hard front-end size
budget, and a single-hue OKLCH palette.

Researched against Django admin and Django Unfold, Laravel Filament v4/v5,
Wagtail, Refine and react-admin, the shadcn/Next.js admin template ecosystem,
and the dense keyboard-first tools (Linear, Attio, Notion, Retool) that current
admin UX is measured against.

---

## Where 1.1 stands

Since this list was last rewritten: personal access tokens (3.1) and the CRUD
hooks in 0.7.0; **favourites** and the **audit log** with a per-record History
page and an Activity feed (3.2) in 0.8.0; the **1.0** stability promise, with
the public names pinned by `tests/unit/test_public_names.py`; and in 1.1 the
Django conveniences that were missing from the form and the list — *Save and
add another*, *Save and return to list*, `save_as`, `save_on_top`,
`date_hierarchy`, `prepopulated_fields` and `empty_value_display`.

What is left of Tier 3 is impersonation (3.4); TOTP (3.3) shipped in 1.3.3
and the notification centre (3.5) in 1.3.5. The audit log 3.4 was waiting for
now exists.

`fastfort/contrib/` now holds the audit log. Rate limiting lives in `auth/`,
soft delete in `admin/`.

## Where 0.5.0 stood

Shipped and not to be re-proposed: list views with sorting, search, filters,
pagination, bulk actions and deletion planning; **column visibility** and
**saved views**; **soft delete** with a trash view and restore; CSV/Excel/JSON
import and export; a widget dashboard with server-drawn SVG charts; every
common field type including PostGIS geometry and pgvector; Argon2id, sessions,
JWT, CSRF, lockout, rate limiting, sign-in records and account protection; an
OKLCH single-hue theme with light/dark/system, 11 languages and RTL; a command
palette, related-object popups and live list updates; two ORM backends behind
one adapter contract.

At the time, `fastfort/contrib/` was an empty placeholder; see above for
where each of its three promises ended up.

---

## Tier 1 — the two parity gaps that block modelling

These are the only items on this roadmap that a project can hit a wall on. Both
are form-layer, both are server-rendered by nature, and neither needs a new
adapter method.

### 1.1 `inlines` — related objects on the parent's form

**The gap.** There is no way to edit an order and its lines on one page. A
project models `Order` and `OrderLine`, registers both, and gets two unrelated
list views: adding three lines to an order means three round trips through a
separate page, picking the parent from a dropdown each time.

This is the single most-used advanced feature of the Django admin
(`TabularInline` / `StackedInline`), and Filament's equivalent — relation
managers — is what its own users describe as the reason to choose it. FastFort
has `ModelAdmin` options for display, filtering, search, ordering, relations,
read-only fields, passwords, labels, icons, widgets, export, import, actions
and soft delete. It has nothing for this.

```python
class OrderLineInline(admin.TabularInline):
    model = OrderLine
    fk_name = "order"  # inferred when unambiguous
    extra = 1  # blank rows offered
    fields = ("sku", "quantity", "unit_price")
    can_delete = True


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    inlines = (OrderLineInline,)
```

**Why it fits.** Inline formsets are server-rendered by construction — a
`<fieldset>` of repeated rows inside the parent's `<form>`, posted in one
request — which is how the Django admin has always done it and why it works
with scripting off. Script adds "Add another row" and "Remove"; without it the
server renders `extra` blank rows and a delete checkbox, which is Django's own
fallback too.

**What it costs.** The real work is transactional, not visual: parent and
children have to save inside one `UnitOfWork`, a child's validation error has
to re-render the whole parent form with every typed value intact, and a child
row deleted in the same request as a parent edit must not leave a half-write
behind. Both backends need a way to fetch children for a parent, which
`ListQuery` plus a filter already expresses.

The introspection is already there: `spec/` types reverse foreign keys as
`FieldType.REVERSE_FK`, and `Form._visible_specs` skips them today with a
docstring saying *"editing them belongs on the other model's page"*. That
sentence is the assumption this feature revisits — the relation is already
described, it was simply never given anywhere to render.

**Size:** the largest item on this roadmap. Worth doing first anyway.

---

### 1.2 `fieldsets` — sections, and tabs on a long form

**The gap.** `model/form.html` renders `{% for field in form.fields %}` into one
`auto-fit` grid. A model with 25 columns produces 25 controls in a single wall,
in spec order, with no grouping, no headings and nothing collapsed. Every admin
this project is measured against solved this years ago: Django's `fieldsets`
with a `collapse` class, Unfold's tabs, Filament v4's per-page schemas.

```python
class ProductAdmin(admin.ModelAdmin):
    fieldsets = (
        (None, {"fields": ("name", "sku", "category")}),
        ("Pricing", {"fields": ("price", "cost", "tax_rate")}),
        ("Logistics", {"fields": ("weight", "dimensions"), "collapsed": True}),
    )
```

**Why it fits.** `Form` already builds `list[FormField]`; this adds a grouping
pass over the same list and a template that iterates sections. A collapsed
section is `<details>` — open without script, exactly like the filter panel and
the export menu already are.

**What it costs.** Small, and it makes 1.1 better: an inline is naturally its
own section, so the two share a layout primitive. Validation should reject a
field named twice or omitted entirely, the same way `list_display` is checked
today, and a `ConfigurationError` naming every problem at once.

**Size:** small. Highest value-per-line on this list.

---

## Tier 2 — the things that make an admin feel fast

This is what current admin design is actually about. The research is
consistent: *density, inline editing, and keyboard support*, with "quiet
chrome" — borders and shadows receding, hierarchy carried by type weight and
spacing, colour reserved for state and meaning. FastFort's visual language is
already there; what is missing is the interaction layer on top of the table.

### 2.1 Expose the density control that already exists

`UISettings.density` retunes every `--ff-space-*` token through one
`--ff-density` multiplier, and `Theme.root_attributes()` writes
`data-ff-density` on the root. It has worked since before 0.4.0 and **there is
no control anywhere in the interface that sets it** — a deployment can only
change it in Python, and a person reading the table cannot change it at all.

Add it to the appearance panel beside theme and accent, stored per browser like
the other two. Nearly free: the CSS, the settings field and the boot-time
attribute all exist.

*(Found while building the 0.5.0 column menu, which briefly grew a second,
table-only density toggle before the collision was noticed. Same attribute
name, two meanings — the reason this belongs in one place.)*

### 2.2 Row keyboard navigation

`j`/`k` or arrows to move the focused row, `Enter` to open it, `x` to tick it
for a bulk action, `/` to jump to search. Linear's table is the reference and
the reason people call it fast; the mechanics are a roving `tabindex` and a
visible focus ring, both of which the stylesheet already knows how to draw.

Pure enhancement — every row is already a link.

### 2.3 Inline cell editing

Edit a scalar cell in the list without opening the form. The constraint decides
the shape: each editable cell is a real per-row `<form>` that posts and
re-renders without script, and `fastfort.js` intercepts it into a `PATCH`-like
update with the live-list machinery that already exists. Restricted to simple
scalars — text, number, boolean, enum, date — because a geometry editor or an
upload card in a table cell is a worse experience than the form it replaced.

Gated behind an opt-in `list_editable`, following Django's own name.

### 2.4 Bulk edit, not just bulk delete

Ticking forty rows currently offers delete and whatever `@admin.action` methods
a project wrote. Setting one field across forty rows — a status, an owner, a
category — is the other thing people select rows for, and it is a form with one
field posted against the same selection the bulk bar already carries.

### 2.5 The loading state during a live update

`data-ff-live` swaps the results fragment; the spinner in the toolbar is the
only signal. A skeleton that preserves row height stops the page jumping, and
is the difference between "fast" and "flickering" on a slow connection.

---

## Tier 3 — governance and operations

Everything here was on the earlier competitive audit and none of it has moved.
Ordered by how cheaply it lands.

### ~~3.1 API token management~~ — **shipped**

Create, scope, expire and revoke personal access tokens from the admin, with a
last-used column and a write-once secret shown exactly once. This is close to a
`ModelAdmin` over a token table plus the hashing `auth/` already does, and it is
the piece a project needs before anything outside the browser can talk to it.

### ~~3.2 Audit log, and the per-record activity timeline~~ — **shipped**

~~`core/hooks.py` already declares `BEFORE_CREATE`, `AFTER_UPDATE`,
`BEFORE_DELETE` and the rest, with documented kwargs — and **nothing in
`admin/site.py` ever emits them.**~~ **Done.** Every write path the admin owns
now emits, with `BEFORE_*` inside the transaction so a listener can veto and
`AFTER_*` after the commit so nothing fires for a change that rolled back.

~~What remains is the listener: an audit log in `contrib/` with its own table,
and the per-record timeline that renders it.~~ **Shipped** —
`fort.enable_audit_log(...)`, a *History* page per record and an *Activity*
feed. Values come from a new `Backend.snapshot`, which reads no database and
omits sensitive columns, so the listener is safe past the commit on both ORMs.

### ~~3.3 TOTP two-factor authentication~~ — **shipped** in 1.3.3

A redirect and a form — no JavaScript, no CSP exception, no new dependency
beyond a TOTP library. Passkeys are the harder half and should not gate this
one: WebAuthn has no non-JS path by design of the standard, so it can only ever
be an *additional* option beside password + TOTP, never the only way in.

### 3.4 Impersonation

"Sign in as this user" from their page, with a persistent banner and a way
back, for reproducing a support report. Fits as a fifth setting in
`admin/protection.py` beside the four that already govern what a deployment
lets the admin do to an account. Must be logged, so it wants 3.2 first, and
must never allow impersonating a superuser from a lower-privileged account.

### ~~3.5 Notification centre~~ — **shipped** in 1.3.5

~~A bell with unread state and a dismissible list.~~ `fort.enable_notifications(...)`
and `await fort.notify(user, title, url=..., level=...)` from anywhere in the
application. The bell is a `<details>` like the account menu, so it needs no
script at all rather than a hidden panel unfolded by a rule; opening an entry
is a form post, because it marks it read. One query per page, and no polling.

---

## Tier 4 — bigger bets, and one scope question

Not scheduled. Listed so the reasoning is on record.

- **Object- and field-level permissions.** The most requested thing in every
  admin ecosystem. Field-level has one hard rule here: it must be
  `FieldSpec.editable` becoming role-aware, never a second flag beside it —
  CLAUDE.md states that boundary is deliberately singular, and a second gate
  that could disagree is a mass-assignment bug waiting to be written.
- **Version history with a field-level diff and revert.** Wagtail and Payload
  both have it; it needs revision storage per model and is a real subsystem.
- **Kanban and calendar views.** A calendar is a server-rendered month grid and
  is easy. Kanban's drag-to-reassign needs a non-JS fallback — a per-card
  "move to…" select — to stay inside the progressive-enhancement rule.
- **Webhooks, scheduled reports, job monitoring.** All three sit behind one
  piece of infrastructure FastFort does not have: a background worker. Build
  the worker once and three features move from "bends a rule" to "fits".
- **Auto-generated public REST/GraphQL API.** Directus and Strapi do this.
  It is not a technical conflict — it is an identity question. It would push
  FastFort from "admin framework" toward "backend-as-a-service", with a second
  HTTP surface carrying its own auth, versioning and support burden. Answer it
  deliberately or not at all.

---

## Suggested sequence

> **Status — 1.1.1.** Tiers 1 and 2 are done, and so are 3.1 and 3.2. Next is
> TOTP (3.3), then impersonation (3.4), which needed the audit log first.
>
> **Status at 0.6.0.** Tiers 1 and 2 are done. `fieldsets`, `inlines`, the
> density control, list keyboard navigation, `list_editable` and
> `bulk_editable` all shipped.
>
> 2.5, the loading state, turned out to be **already built** and better than
> what this file proposed: the stylesheet dims the outgoing rows rather than
> removing them, so the previous answer stays readable and the page never
> collapses mid-request. A skeleton is the worse half of that trade — it
> hides a jump that not emptying the table avoids entirely. Only a test was
> missing. That entry was written from an incomplete read of the CSS.
>
> Next up is Tier 3, starting with API tokens (3.1) and the CRUD hook
> emission that unlocks the audit log (3.2).

| Release | Contents |
|---|---|
| ~~0.6.0~~ | ~~`fieldsets` (1.2), density control (2.1), row keyboard navigation (2.2)~~ — **shipped**, together with `inlines` |
| ~~0.7.0~~ | ~~`inlines` (1.1)~~ — **shipped** in the same round |
| ~~0.9.0~~ | ~~Inline cell editing (2.3), bulk edit (2.4), loading states (2.5)~~ — **shipped** in 0.6.0; 2.5 needed only a test |
| ~~0.7.0~~ | ~~CRUD hook emission (3.2 first half), API tokens (3.1)~~ — **shipped** |
| ~~0.8.0~~ | ~~Audit log + timeline (3.2)~~ — **shipped**, with favourites |
| ~~1.0~~ | ~~Stability promise~~ — **shipped**; TOTP and impersonation moved past it rather than holding it back |
| ~~1.1~~ | ~~Django's save buttons, `save_as`, `save_on_top`, `date_hierarchy`, `prepopulated_fields`, `empty_value_display`~~ — **shipped** |
| ~~1.3.3~~ | ~~TOTP two-factor sign-in (3.3)~~ — **shipped** |
| ~~1.3.5~~ | ~~Notification centre (3.5)~~ — **shipped** |
| 1.3 | Impersonation (3.4) |

`fieldsets` leads because `inlines` renders better on top of it, and because it
is the smallest change that visibly improves every existing form.

---

## The rule this list is written against

Every admin framework surveyed for this roadmap is heavier than FastFort, and
most of them are heavier because they said yes to a list like this one without
asking what each item cost. The budget test exists to make that cost visible:
the whole front end is 93 KB gzipped, and React with ReactDOM is more than that
before a single component is written.

So: an item earns its place by being a thing a project cannot do without it,
not by being a thing another admin has.

## Sources

- [Django admin reference](https://docs.djangoproject.com/en/5.1/ref/contrib/admin/) and [Django Admin UI Modernization (GSoC 2026)](https://forum.djangoproject.com/t/gsoc-2026-django-admin-ui-modernization-responsive-layout-and-visual-refresh/44703)
- [Django Unfold features](https://unfoldadmin.com/features/) · [django-unfold](https://github.com/unfoldadmin/django-unfold)
- [What's new in Filament v4](https://filamentphp.com/insights/leandrocfe-whats-new-in-filament-v4) · [Filament nested resources](https://filamentphp.com/docs/4.x/resources/nesting)
- [Data table UI design reference 2026](https://www.setproduct.com/blog/data-table-ui-design) · [Enterprise data table UX patterns](https://www.pencilandpaper.io/articles/ux-pattern-analysis-enterprise-data-tables)
- [Bulk action UX guidelines](https://www.eleken.co/blog-posts/bulk-actions-ux) · [Bulk editing — Basis Design System](https://design.basis.com/patterns/bulk-editing)
- [Next.js + shadcn admin dashboards 2026](https://adminlte.io/blog/nextjs-admin-dashboards-shadcn/) · [SaaS dashboard design trends 2026](https://adminlte.io/blog/saas-dashboard-design-examples/)
