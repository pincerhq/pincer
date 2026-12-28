# Runtime settings

Pincer reads its settings at three levels:

| Level | What | Changed by | Code |
|---|---|---|---|
| 1. Env vars | `PINCER_*` in the environment, `.env` and `pincer.toml` | Restarting Pincer | `pincer.config.Settings`, `get_settings()` |
| 2. App settings | Values for the whole instance | Admins, through the API | `pincer.config.runtime`, `pincer.services.settings` |
| 3. User settings | Each identity's own values | The identity, through the API | `pincer.config.runtime`, `pincer.services.settings` |

Levels 2 and 3 are **runtime settings**. They are grouped into namespaces such as `tools.email`, and each namespace is described in code by a pydantic model. The database holds only the values someone has overridden.

Some settings stay at level 1 only, and the API never writes them: the database URL, `PINCER_SETTINGS_ENCRYPTION_KEY` and the auth settings.

---

## How a value is chosen

Each field is resolved on its own, from the most specific layer that has a value:

```
user row       (only if the field allows the user scope)
  → app row    (only if the field allows the app scope)
    → env var  (only for fields that allow the app scope)
      → default in code
```

- **An env var sets a default, it does not lock the field.** An app row overrides it. When an operator changes an env var and sees no effect, check the field's source: the API's `GET` shows where each value came from (`default`, `env`, `app`, `user`).
- **Env vars are read once, at startup.** The name is `PINCER_` followed by the namespace and the field, joined with `__`. For example, `smtp_host` in `tools.email` is `PINCER_TOOLS__EMAIL__SMTP_HOST`. A model can keep old names as aliases. Any of the names exported in the environment beats all of them in a `.env` file.
- **A user-only field has no env var.** So no env var can give every user the same credentials.
- Resetting a field deletes its row, and the next layer down applies again.

Values are stored in `pincer_settings`, one row per overridden field:

| Column | Meaning |
|---|---|
| `profile_id` | NULL for an app row; the identity's profile otherwise. A rename changes nothing, since rows point at the profile's id |
| `key` | The full dotted path: `tools.email.smtp_host`, `tools.email.accounts.primary.username` |
| `value` | The JSON value; NULL for a secret |
| `secret`, `key_version` | The encrypted value of a secret field, and which key sealed it |
| `updated_at`, `updated_by` | When the row was last written, and by whom |

---

## Writing a namespace

A namespace is a `RuntimeSettings` subclass:

```python
from typing import Annotated

from pydantic import SecretStr

from pincer.config.runtime import APP, USER, AppOnly, Collection, RuntimeEntry, RuntimeSettings, UserOnly


class EmailAccount(RuntimeEntry, scopes={USER}):
    imap_host: str = ""  # falls back to tools.email.imap_host
    username: str = ""
    password: SecretStr = SecretStr("")

    def missing(self) -> list[str]:
        needed = [name for name in ("imap_host", "username") if not getattr(self, name)]
        return needed + ([] if self.password.get_secret_value() else ["password"])


class EmailSettings(RuntimeSettings, namespace="tools.email", scopes={APP}):
    imap_host: str = ""  # the company mail server, inherited by every account
    signature: Annotated[str, UserOnly] = ""
    accounts: Annotated[dict[str, EmailAccount], Collection(ids={"primary"}, max_entries=1)] = {}
```

- **Scopes.** `scopes=` gives the default scopes of every field in the model. `AppOnly` or `UserOnly` in a field's `Annotated` metadata overrides them. A field allowed in both scopes is inherited: with no user row, the app row applies.
- **Secrets.** A `SecretStr` field (or `SecretStr | None`) is a secret. It is encrypted when stored, and the API never returns it (see below). A `SecretStr` inside another type (`dict[str, SecretStr]`, `list[SecretStr]`) is refused when the registry is built: it would be stored as its mask, `**********`.
- **Defaults.** Every field needs a default.
- **Validation.** Use ordinary pydantic types, constraints and field validators. A field validator checks one value. Rules that span several fields belong in `missing()`.
- **Completeness is separate from validity.** Saving checks each value but never refuses a partial setup: a user can save a username before the server is set. `missing()` returns the fields still needed before the namespace can be used; `self.unset("host", "password")` lists those of the named fields that are empty (`None`, a blank string or an empty secret). A namespace's missing list is its own `missing()` plus the `missing()` of each collection entry that exists, as `<collection>.<id>.<field>`. Whether an entry must exist at all is the namespace's own rule. A tool that needs one entry takes the entry model, and the entry says what it lacks.
- **Collections.** A `dict[str, SomeEntry]` field marked `Collection(ids=..., max_entries=..., default=...)` holds keyed entries, stored as `<namespace>.<field>.<id>.<entry field>`.
  - Only the listed ids are allowed.
  - At most `max_entries` entries may exist at once, counted on what each identity sees: its own entries plus the app's. A change that would add entries beyond that is refused. An app change counts every identity's view. A view that is already over the limit can still be edited.
  - `default` is the entry a tool gets.
  - An entry field with no value of its own falls back to the namespace-level field of the same name.
  - Lists of plain values (such as folder names) are one JSON value in one row. Only lists of records become collections.
- Code reads settings through `pincer.services.settings.SettingsService`, where `user` is an identity name or `None` for the app level:
  - `await SettingsService().get(EmailSettings, user)` returns the resolved model;
  - `resolve(...)` returns the model and its missing list from one read;
  - `get_entry(EmailAccount, user)` returns one collection entry with its fallbacks filled in, whether it exists yet or not.
  - `write_stamp(EmailSettings, "use_system_mailbox", user)` returns a marker of the stored write that sets a field (the identity's row, else the app's), changing with every write; None while the env or the default supplies it. A caller can tell one change from the next without reading `pincer_settings` itself.

  `pincer.config.runtime` is the schema half: the models, the registry, the resolution rules and the encryption. It touches no database, because config sits below the data layer.

### The registry

Defining a class does not turn the namespace on. Each namespace is listed in `NAMESPACES` in `src/pincer/config/runtime/registry.py` (a function, `_namespaces()`, read as that name: the models import `pincer.config.runtime`, so they are imported only once it has loaded), so whether a namespace exists never depends on which modules a process happened to import.

The registry is built once per process. A broken schema stops `pincer run` and the API at startup, in these cases:

- two models claim the same namespace;
- a namespace starts with a top-level name that is not `system`, `integrations`, `channels` or `tools`;
- one namespace nests inside another (`tools.email` and `tools.email.smtp`);
- a field has no scope or no default;
- one env var is claimed by two fields, or by a runtime field and a level-1 `Settings` field;
- an env var holds a value the field does not accept.

Two tests keep the code and the registry in step:

- a test fails when a `RuntimeSettings` subclass in a `settings.py` under `src/pincer` is missing from `NAMESPACES`;
- another compares every registered key and env var name with the committed list in `tests/fixtures/settings_keys.txt`.

### Naming rules

1. **Name the subject, not the module.** Use `tools.email`, not `tools.builtin.email_tools`. The namespace is the start of every env var name, API path and stored key, so it must not change when code moves.
2. **Start with a known top-level name:** `system`, `integrations`, `channels` or `tools`. Adding a new one is a deliberate change to `TOP_LEVEL`.
3. **Format:** lowercase segments of `[a-z][a-z0-9_]*`, separated by dots, at least two of them. Collection entry ids follow the same segment format.
4. **Never nest** one namespace inside another: every key belongs to exactly one namespace.
5. **A namespace is permanent once released.** Renaming a namespace or a field needs four things:
   - a `RENAMED` entry (old key → new key);
   - a data migration that applies it with `pincer.db.migration_helpers.rename_settings(bind, {...})`, given a frozen copy of the map. Secrets move as they are, and where an owner already has a row under the new key, that row is kept;
   - the old env var name kept as an alias;
   - an updated `settings_keys.txt`.

### Package layout

A package with runtime settings uses this layout:

```
<package>/
    __init__.py    # the package's public names, re-exported
    settings.py    # one RuntimeSettings model and its namespace
    <role>.py      # the implementation, named for what it does: tools.py, mail.py, …
```

`settings.py` imports only pydantic and `pincer.config.runtime`, never the implementation or its libraries (IMAP clients, SDKs). The registry and the schema endpoint can then load every schema without loading the code behind it.

---

## Tools

A tool handler gets its settings by declaring a parameter typed as a settings model:

```python
async def email_check(limit: int = 10, *, account: EmailAccount) -> str: ...
```

For each call, `ToolRegistry`:

1. takes the caller's identity (`pincer_user_id`) from the tool context;
2. resolves the namespace, or the collection's default entry, for that identity;
3. if `missing()` is not empty, answers *"email_check is not configured: missing username, password. Add them in Settings."* without calling the handler;
4. otherwise calls the handler with the model.

The parameter is not part of the tool's schema, so the model cannot pass it. Tests call the handler with a model directly.

- **A namespace or one entry.** A parameter typed as the namespace model gets the whole namespace. A parameter typed as a collection's entry model gets that collection's `default` entry, with its fallbacks filled in, even before the entry has a row (its `missing()` then names what to set). A tool that works on another entry reads it through `SettingsService.get_entry(..., entry_id=...)`.
- **A fallback entry.** `ToolRegistry.set_entry_fallback(EntryModel, fallback)` has `fallback(user)` asked when the identity's own entry is incomplete; a complete entry it returns is injected instead, and None keeps the "not configured" answer, which still names the identity's own missing fields. A fallback that supplies credentials returns None unless the caller is an active identity (not a guest's stand-in id, not deactivated), so the rule above holds. It is asked on every call, so it may follow settings that change at runtime. The email tools use it for the temporary `tools.email.use_system_mailbox` switch (see [Tools](tools.md)).
- **Checked at registration.** The parameter's type must be the model alone: `EmailAccount | None` is refused, since it would be neither injected nor hidden. The model must be registered (a namespace in `NAMESPACES`, or the entry model of one of its collections). Either mistake raises `SettingsSchemaError` when the tool is registered, not on its first call.
- **No identity means the app's values.** When the context has no `pincer_user_id` (an MCP export, for example), or the name has no profile, the tool resolves with the app layer alone: the app settings are the shared default for everyone. A value that must belong to one identity, such as a mailbox password, goes in a user-only field (`UserOnly`, or an entry model with `scopes={USER}`). With no identity that field is unset, so `missing()` names it and the tool answers "not configured" instead of using anyone's credentials.

---

## Secrets

- Secret values are encrypted with AES-GCM using `PINCER_SETTINGS_ENCRYPTION_KEY`, which is 32 random bytes in urlsafe base64:

  ```bash
  python -c 'import os,base64;print(base64.urlsafe_b64encode(os.urandom(32)).decode())'
  ```

- Without the key, secret settings cannot be saved, and stored ones cannot be read; `pincer doctor` warns about this. **Keep the key**: losing it makes every stored secret unreadable.
- Each sealed value is bound to its row's id. A ciphertext copied into another row, whether another field's or another identity's, does not open. The row itself can change its key (a rename) or its profile (a merge) without being sealed again.
- `key_version` records which key sealed a value. There is one key today, and a value sealed with another version is treated as unreadable.
- The API never returns a secret, not even part of one. A read shows only `{"set": true}`.
- Since a form never gets the secret back, an empty secret (`""`) in a change leaves the stored one as it is. Send `null` to reset it.
- **The key cannot be rotated yet.** Changing `PINCER_SETTINGS_ENCRYPTION_KEY` makes every stored secret unreadable: tools report them as not configured, and `pincer doctor` warns with how many do not open. Restore the old key, or save the secrets again under the new one.

---

## Dashboard

**Settings** shows the app settings (admins only), and **Account** the signed-in identity's own under "My settings". Both forms are drawn from the schema below, so a new namespace appears without dashboard changes; its title comes from `TITLES` in `dashboard/src/components/settings/SettingsSections.tsx`, else its key is shown. A field that is not a boolean, number or string is shown read-only.

## API

| Route | Who |
|---|---|
| `GET /api/settings/schema?scope=user` | Any signed-in identity |
| `GET /api/settings/schema?scope=app` | Admins |
| `GET`, `PATCH /api/settings/app/{namespace}` | Admins |
| `GET`, `PATCH /api/me/settings/{namespace}` | The signed-in identity, for its own settings |

**`GET`** returns the value and source of each field the view's scope may set (the user scope for `/api/me/…`, the app scope for `/api/settings/app/…`, as in the schema), what each would be without the view's own rows, and everything still missing. An identity does not see the values of app-only fields:

```json
{
  "namespace": "tools.email",
  "values": {
    "signature": {"value": "Alice", "source": "user"},
    "accounts": {"primary": {"imap_host": {"value": "imap.alice.test", "source": "user"},
                             "username": {"value": "alice", "source": "user"},
                             "password": {"value": {"set": true}, "source": "user"}}}
  },
  "inherited": {
    "signature": {"value": "", "source": "default"},
    "accounts": {"primary": {"imap_host": {"value": "mail.example.com", "source": "app"},
                             "username": {"value": "", "source": "default"},
                             "password": {"value": {"set": false}, "source": "default"}}}
  },
  "missing": []
}
```

- `values` lists only the collection entries that exist; `{}` means none yet.
- `inherited` is nested like `values` and holds what each field falls back to when its own row in the view's scope is reset: in the user view the app row, then (an entry field) its namespace-level field, the env var and the default; in the app view the env var and the default. An entry field's namespace-level field resolves in full, the view's own scope included: resetting the entry field leaves it as it is. Its collections also list the default entry when it does not exist yet, so a client can show what a new entry starts from. Secrets read `{"set": bool}`, as in `values`.

**`PATCH`** sends only the changed fields, nested the same way: `{"accounts": {"primary": {"username": "alice"}}}`.

- `null` resets a field.
- Setting an entry to `null` resets every field of the entry the caller may set. Fields outside the caller's scope (an app-level server, for example) stay inherited.
- Errors:
  - an unknown namespace returns **404**;
  - an unknown field, a field outside the caller's scope, an entry id that is not allowed, or an invalid value returns **422**, with the reason for each field, and nothing is saved.

**Schema.** The schema endpoint returns a JSON Schema tree nested by namespace segment, with only the fields the scope may set. Frontends render their forms from it. Secret fields are marked `writeOnly`.

**Audit.** Every change writes one `config_change` entry to the audit log, recording who made it, which scope and which keys. Secret values are recorded as `<redacted>`.

### Admins

Only admin identities, in a signed-in session, may read or change app-level settings. An admin's API key gets **403** on these routes: it is long-lived and often embedded somewhere, and app settings hold shared hosts and credentials. It can still reach the identity's own settings under `/api/me/settings/…`. To make an identity an admin, or take it back:

```bash
pincer identity set alice --admin
pincer identity set alice --no-admin
```

Neither the `[identity]` TOML nor the API can set this flag.

---

## Identity merge

When an identity is merged into another (`rename_identity` onto a name that already exists), its settings move **per namespace or per collection entry, never field by field**:

- where the target already has any row in that group, the target keeps its own rows and the merged identity's rows there are deleted;
- otherwise the merged identity's rows move to the target.

Mixing fields would produce, for example, a mailbox with one identity's username and the other's password. Secrets move as they are, since their seal is bound to the row, not to its owner.

A moving entry joins the target's collection only while the entries the target sees stay within `max_entries`. The collection's default entry goes first, then the rest by id. Entries that don't fit are deleted.

Changes to one namespace run one at a time: a change holds a write lock on its namespace until its transaction ends, and a merge takes the lock of every namespace before it reads any rows. On Postgres that is an advisory lock; on SQLite it is the database write lock. When an identity is pruned (`PINCER_IDENTITY_MANAGEMENT=sync`), its settings go with it.

---

## `pincer doctor`

The `runtime_settings` check is **critical** when the schema does not build. It **warns** in four cases about the stored rows:

- **Missing key:** secret rows are stored but `PINCER_SETTINGS_ENCRYPTION_KEY` is not set.
- **Wrong key:** stored secrets that the key does not open, typically after the key changed. The check opens each one and reports how many fail.
- **Renamed keys:** stored keys listed in `RENAMED` whose data migration has not run yet. These rows are ignored until it runs.
- **Unregistered keys:** stored keys that no registered field claims anymore. These rows are ignored when reading. A renamed field needs a `RENAMED` entry; rows of a removed field can be deleted.

It also warns when the stored rows cannot be read, for example when the database is locked or unreachable. It is skipped only when the database, or its `pincer_settings` table, does not exist yet.
