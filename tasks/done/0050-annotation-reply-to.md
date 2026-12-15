---
id: 0050
title: Annotation replies — optional reply_to reference on annotations
owner: claude-sonnet (coordinator t1d)
depends-on: none
branch: task/0050-annotation-reply-to
---

# 0050 Annotation replies (`reply_to`)

## Why (Eli, 2026-12-15)
"if i see a note from my team as im reading, the interface should support
adding my comment to the same highlight." Agreed design: a reply is the
replier's **own** annotation (normal per-user row, copied locator/color, text in
`note`) carrying a reference to the teammate annotation it answers. No writes to
anyone else's row; teammate read-only rule unchanged. The app side is vreader
task 0227, which depends on this.

## Deliverables
1. **Spec** (`docs/specs/sync-protocol.md`): add optional `reply_to` to the
   annotation data model and field table: `{"user_id": uuid, "annotation_id": uuid}`
   or null. Allowed on `highlight` and `note` kinds only (reject on bookmark/ink
   with the existing validation error shape). Immutable after create (a push
   that changes it on an existing row → validation error; null→same is fine).
   One level only: clients point at the root; server does not need to
   enforce root-ness (state that). The referenced annotation need not exist or
   stay visible: the server does **not** validate the target (it may be a
   teammate's row the caller can't see later, or deleted); clients render a
   reply whose parent is missing as a normal standalone highlight. Note that
   a reply carries its own full locator.
2. **Migration**: two nullable columns `reply_to_user_id uuid`,
   `reply_to_annotation_id uuid` on `annotations` (both null or both set; CHECK
   constraint), no FK (the target is another user's UUID namespace and may be
   tombstoned). Index `(reply_to_user_id, reply_to_annotation_id)` only if a
   query uses it; otherwise skip.
3. **Sync**: accept on push (create), return in `/v1/sync/changes`, in the
   teammate feed `/v1/team/changes`, and in REST annotation reads, as
   `reply_to` object or null. Nulled on tombstones like other payload columns.
   Older clients that omit the field keep working (absent = null; an update
   that omits it must not clear it).
4. **Web**: on the annotations/book pages, show a reply as "↳ reply to
   <username>" under or beside the parent when the parent is visible, else as
   a normal annotation with a small "reply" marker. Cheap version only; keep
   it in files already touched.
5. **Tests**: create with reply_to round-trips through own feed and teammate
   feed; reply_to on bookmark/ink rejected; half-set rejected; changing it on
   update rejected; omitting it on update preserves it; tombstone nulls it;
   reply to a teammate annotation that is later deleted still syncs.

## Done when
CI green, prod updated (migration), spec section updated.
