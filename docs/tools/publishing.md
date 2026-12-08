# Publishing & Deployment

Tools for deploying apps, promoting releases, and managing rollouts.

## Tracks

The Play Store uses four release tracks:

| Track | Purpose |
|---|---|
| `internal` | Internal testing (up to 100 testers) |
| `alpha` | Closed testing |
| `beta` | Open testing |
| `production` | Public release |

Releases typically flow: `internal` → `alpha` → `beta` → `production`

## Release options

`deploy_app`, `deploy_app_multilang` and `promote_release` also take:

| Parameter | Type | Default | Description |
|---|---|---|---|
| `release_name` | string | version name | Name shown in the Play Console only |
| `in_app_update_priority` | int | `0` | 0 to 5, read by the app's in-app update code. The Console cannot set it, and it cannot change after the rollout starts |
| `draft` | bool | `false` | Create the release without publishing it. It replaces an earlier draft; the live releases stay on the track. If a staged rollout is running, check it with `get_releases` afterwards. Publish the draft with `update_rollout` or in the Console |
| `countries` | list | all | Limit a staged rollout on `production` to these countries, e.g. `["VN"]` |
| `rest_of_world` | bool | `false` | With `countries`, also include Play's "rest of world" |
| `device_tier_config_id` | string | none | Only when deploying a bundle: device tier config ID, or `LATEST` |

`promote_release` keeps the name and the update priority of the source release unless you
give others.

## After a rejection

When Google has rejected an update, it may refuse to send further changes for review by
itself. Every tool that changes a release or the store page then fails and says so. With
`PLAY_STORE_MCP_NOT_SENT_FOR_REVIEW=1` the change is saved instead, and the result has a
`review_notice`: users get nothing until you send the changes for review under
**Publishing overview** in the Play Console. The setting does nothing in other cases.

---

## deploy_app

Deploy an APK or AAB file to a Play Store track.

| Parameter | Type | Required | Default | Description |
|---|---|---|---|---|
| `package_name` | string | Yes | — | App package name (e.g., `com.example.myapp`) |
| `track` | string | Yes | — | Release track: `internal`, `alpha`, `beta`, `production` |
| `file_path` | string | Yes | — | Absolute path to APK or AAB file |
| `release_notes` | string | No | `null` | Release notes for this version |
| `release_notes_language` | string | No | `en-US` | Language code for release notes |
| `rollout_percentage` | float | No | `100.0` | Rollout percentage (0–100) |
| `validate_only` | bool | No | `false` | Google checks the release, then it is discarded; nothing is published |

```python
deploy_app(
    package_name="com.example.myapp",
    track="internal",
    file_path="/path/to/app-release.aab",
    release_notes="Bug fixes and performance improvements",
    rollout_percentage=100.0
)
```

!!! tip "Staged Rollout"
    Set `rollout_percentage` to less than 100 for a staged rollout. Use `update_rollout` to increase later.

    ```python
    deploy_app(
        package_name="com.example.myapp",
        track="production",
        file_path="/path/to/app-release.aab",
        rollout_percentage=10.0
    )
    ```

---

## deploy_app_multilang

Deploy with release notes in multiple languages.

| Parameter | Type | Required | Default | Description |
|---|---|---|---|---|
| `package_name` | string | Yes | — | App package name |
| `track` | string | Yes | — | Release track |
| `file_path` | string | Yes | — | Absolute path to APK or AAB file |
| `release_notes` | dict | Yes | — | Language code → release notes mapping |
| `rollout_percentage` | float | No | `100.0` | Rollout percentage (0–100) |
| `validate_only` | bool | No | `false` | Google checks the release, then it is discarded; nothing is published |

```python
deploy_app_multilang(
    package_name="com.example.myapp",
    track="production",
    file_path="/path/to/app-release.aab",
    release_notes={
        "en-US": "Bug fixes and improvements",
        "es-ES": "Corrección de errores y mejoras",
        "fr-FR": "Corrections de bugs et améliorations",
        "de-DE": "Fehlerbehebungen und Verbesserungen"
    },
    rollout_percentage=25.0
)
```

---

## promote_release

Promote a release, with all its version codes, from one track to another.

| Parameter | Type | Required | Default | Description |
|---|---|---|---|---|
| `package_name` | string | Yes | — | App package name |
| `from_track` | string | Yes | — | Source track |
| `to_track` | string | Yes | — | Destination track |
| `version_code` | int | Yes | — | Version code to promote |
| `rollout_percentage` | float | No | `100.0` | Rollout percentage on target track |
| `validate_only` | bool | No | `false` | Google checks the release, then it is discarded; nothing is published |

```python
promote_release(
    package_name="com.example.myapp",
    from_track="beta",
    to_track="production",
    version_code=42,
    rollout_percentage=20.0
)
```

---

## get_releases

Get release status for all tracks of an app.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `package_name` | string | Yes | App package name |

Returns a list of tracks, each containing their releases with status, version codes, rollout percentage (0 for a draft), release notes, in-app update priority and country limits.

```python
get_releases("com.example.myapp")
```

---

## halt_release

Halt a staged rollout. Stops the release so users stop receiving updates. If Google refuses to halt a release that is limited to some countries, the limit is removed and the result says so.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `package_name` | string | Yes | App package name |
| `track` | string | Yes | Track containing the release |
| `version_code` | int | Yes | Version code to halt |

```python
halt_release(
    package_name="com.example.myapp",
    track="production",
    version_code=42
)
```

---

## update_rollout

Update the rollout percentage for a staged release. Set to 100 to complete the rollout; the release then replaces the previous full one. This also publishes a draft, which replaces an older release that is still in a staged rollout. If a release in its place looks newer, the tool refuses. With several version codes it compares the lowest ones that the two releases do not share.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `package_name` | string | Yes | App package name |
| `track` | string | Yes | Track containing the release |
| `version_code` | int | Yes | Version code of the staged release |
| `rollout_percentage` | float | Yes | New rollout percentage (0–100) |
| `validate_only` | bool | No | Default `false`. Google checks the release, then it is discarded; nothing is published |
| `all_countries` | bool | No | Default `false`. Remove the release's limit to certain countries. Needed to complete a release that has one |
| `countries` | array of string | No | Limit a staged rollout on production to these countries, e.g. `["VN"]`. They replace the current limit |
| `rest_of_world` | bool | No | Default `false`. With `countries`, also include Play's "rest of world" |

```python
# Increase rollout to 50%
update_rollout(
    package_name="com.example.myapp",
    track="production",
    version_code=42,
    rollout_percentage=50.0
)

# Complete the rollout
update_rollout(
    package_name="com.example.myapp",
    track="production",
    version_code=42,
    rollout_percentage=100.0
)
```

---

## get_app_details

Get app metadata including title, description, and developer info.

| Parameter | Type | Required | Default | Description |
|---|---|---|---|---|
| `package_name` | string | Yes | — | App package name |
| `language` | string | No | `en-US` | Language code for localized content |

Returns: `title`, `short_description`, `full_description`, `default_language`, `developer_name`, `developer_email`, `developer_website`, `developer_phone`

```python
get_app_details("com.example.myapp", language="en-US")
```
