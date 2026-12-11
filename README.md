# Brightspace Hermes Bridge

A native Hermes plugin for Brightspace. It uses Hermes’ `browser_exec` tool for sign-in, session cookies, and requests made inside the browser. It discovers the tenant’s Brightspace API versions at runtime and uses the permissions of the signed-in account.

## Install

`$HERMES_HOME` refers to the home directory Hermes already uses for your active configuration. Substitute that path in the commands below if the variable is unset in your shell.

Clone this project into `$HERMES_HOME/plugins/brightspace-hermes-bridge`, then check and enable the plugin.

```sh
hermes plugins doctor --ci "$HERMES_HOME/plugins/brightspace-hermes-bridge"
hermes plugins enable brightspace-hermes-bridge
```

**Browser Use is required.** If you haven’t enabled it yet, run `hermes tools` and enable **Browser Automation** for the chat surface you use. The bridge requires Hermes 1.0.0 or later on a Unix-like host. Start a new Hermes session after setup to pick up the plugin’s tools.

## Brightspace environment variables

Set these variables in `$HERMES_HOME/.env` or in the environment that starts Hermes. The [dotenv template](.env.example) uses the same names and defaults.

| Variable | Required or optional | What it does |
| --- | --- | --- |
| `BRIGHTSPACE_BASE_URL` | **Required** | Sets the HTTPS origin of the Brightspace site Hermes reads. Use the site address without a path or query, such as `https://mycourses.example.edu`. |
| `BRIGHTSPACE_USERNAME` | **Required for automatic sign-in** | Supplies the username you normally enter on your institution’s sign-in page. Use your school username or email address as required by that page. |
| `BRIGHTSPACE_PASSWORD` | **Required for automatic sign-in** | Supplies the password for that username. Duo approval happens separately in Duo Mobile. |
| `BRIGHTSPACE_LOGIN_URL` | Optional * | Sets the full URL that starts sign-in. Use it when your institution has a separate single sign-on entry point. The default is `/d2l/home` on the base URL. Keep the `entityId` query parameter if your school’s link includes it because it identifies the SAML identity provider. The bridge also trusts the origin of the configured login URL for credential entry. |
| `BRIGHTSPACE_LOGIN_ORIGINS` | Optional * | Lists additional HTTPS origins where the bridge may enter your credentials after a redirect. For example, use `https://sso.cc.example.edu` if that host shows your school’s sign-in form. Supply only origins you trust and separate multiple entries with commas. |
| `BRIGHTSPACE_LOGIN_BUTTON_SELECTOR` | Optional | Identifies the button or link that opens single sign-on when the entry page requires a click. Use a CSS selector for that control if the bridge cannot detect it. |
| `BRIGHTSPACE_USERNAME_SELECTOR` | Optional | Identifies the username field by CSS selector, such as `#username`. Leave unset to use automatic field detection. |
| `BRIGHTSPACE_PASSWORD_SELECTOR` | Optional | Identifies the password field by CSS selector, such as `#password`. Leave unset to use automatic field detection. |
| `BRIGHTSPACE_SUBMIT_SELECTOR` | Optional | Identifies the button that submits the current credential step, such as `button[type="submit"]`. Set it when the bridge fills the fields but chooses the wrong button or cannot find one. |
| `BRIGHTSPACE_SAVE_COOKIES` | Optional | Defaults to `true` so a fresh bridge browser session can reuse Brightspace cookies while the same Hermes process is running. Set it to `false` to clear the bridge’s in-memory cache and disable that reuse. Your browser provider controls its own cookie storage. |
| `BRIGHTSPACE_DUO_AUTO_PUSH` | Optional | Defaults to `true`, so the bridge selects Duo Push if Duo presents a choice. You still approve the request in Duo Mobile. Set it to `false` if you want to choose the method yourself in the browser. |
| `BRIGHTSPACE_ACTIVE_ONLY` | Optional | Defaults to `true`, so requests across your enrollments start with active courses. Set it to `false` to include inactive enrollments in those requests. |
| `BRIGHTSPACE_BROWSER_TIMEOUT` | Optional | Caps each call to Hermes’ browser tool in seconds. The default is `120` and allowed values are `20` through `1800`. |
| `BRIGHTSPACE_DOWNLOAD_ROOT` | Optional | Sets the directory on the Hermes host that contains all download, sync, and calendar export destinations. It defaults to `~/Documents/Brightspace`. Use an absolute path or a path beginning with `~/`. Hermes’ write policy, including `HERMES_WRITE_SAFE_ROOT` when set, also applies. |
| `BRIGHTSPACE_MAX_FILE_MB` | Optional | Optionally limits individual downloads and attachments in MiB to control bandwidth and disk use. Leave it unset or set it to `0` for no per-file cap. The browser deadline and the bulk sync limit (`maxTotalMB`) still apply. |
| `BRIGHTSPACE_MEDIA_ORIGINS` | Optional | Lists additional HTTPS video-player origins the bridge may open to look for captions, such as `https://video.example.edu`. Separate multiple origins with commas. |

\* You might need to configurate these two settings if your institution uses a redirection (e.g., Duo universal prompt). This is what worked for me:

```dotenv
BRIGHTSPACE_LOGIN_URL=https://mycourses.example.edu/d2l/lp/auth/saml/initiate-login?entityId=https%3A%2F%2Fsso.cc.example.edu%2Fidp%2Fshibboleth
BRIGHTSPACE_LOGIN_ORIGINS=https://sso.cc.example.edu
```

## Automatic sign-in and Duo

Ask Hermes for what you need from Brightspace, such as your courses or upcoming deadlines. The requested tool opens the browser, fills the configured credentials, and advances through the login controls. A valid in-browser or saved session skips form entry.

When Duo is required, Hermes pauses the request and shows the instructions in the current chat. Enter the displayed three-digit number in Duo Mobile if one appears, or tap **Approve** for a regular push. Confirm in Hermes once you have approved it. Hermes checks the same browser session and resumes the original Brightspace request. A chat surface without interactive prompts can relay the challenge as a chat reply and resume when you respond there.

For a custom login flow, set the exact identity-provider origins and the CSS selectors for the credential fields or buttons if necessary. An unattended run with a pending Duo challenge returns the approval status so a user can resume it in an interactive session.

### Session reuse

The bridge can reuse cookies across browser sessions within one Hermes process. To retain a session across Hermes restarts, configure persistence in your Hermes browser provider. The bridge scopes its in-memory cache to the Hermes home, tenant and account. Sign out to clear that cache and the Brightspace cookies in the current browser. Sign-out also removes the legacy cookie file if one is present.

## Access and storage

- The selected Hermes browser connects to the configured Brightspace tenant, its sign-in provider, and Duo when required. It can also open video-player links and query a linked public Simple Syllabus library. The syllabus lookup sends the course subject, number, and section to the library.
- The bridge retrieves credentials through Hermes’ scoped secret API and passes them to Browser Use through a private local socket during the tool call. It submits them only on configured sign-in origins. Brightspace API requests use the browser’s existing session. Session cookies and passwords stay in memory during bridge operations. Any browser-provider persistence is managed separately by Hermes or the provider.
- Downloads use private temporary files before they are saved to the directory you specify. Course sync reads its local manifest and writes the saved-file record. Inline PDF extraction can run a local `pdftotext` executable if it is installed. The local socket and transfer work end with the tool call.
- The bridge does not report usage or send telemetry.

## Tools

| Tool | Actions |
| --- | --- |
| `brightspace_courses` | List courses, read grades and deadlines, view the calendar, and export deadlines |
| `brightspace_coursework` | Read assignments, quizzes, rubrics, and released feedback |
| `brightspace_content` | Browse or search course content, read syllabi, announcements, discussions, and video transcripts |
| `brightspace_files` | Read attachments, download and sync course files, and track saved files |
| `brightspace_people` | Read the classlist, email addresses, and groups |
| `brightspace_submissions` | Read assignment folders, staff-visible submissions and feedback, and download submitted files |
| `brightspace_session` | Check configuration, sign in on explicit request, and sign out |

Multi-source results report when a source could not be read.

Choose an existing absolute directory inside the Brightspace download root for downloads and sync. Calendar exports default to that root and create it when needed. Hermes’ write guard checks each output file and each directory the bridge creates. PDF text requires `pdftotext` on the Hermes host or `pypdf` in Hermes’ Python environment. Office and plain-text formats are read in Python. Video transcripts depend on the caption tracks and transcript UI the player exposes to the browser. Staff tools require the corresponding Brightspace permissions.
