# ESOUI Addon Code Checker (`esoui_codecheck.py`)

A modular, cross-platform (**Windows, macOS, and Linux**) Python CLI tool for downloading, validating, and reviewing **The Elder Scrolls Online (ESO)** add-ons hosted on [ESOUI / MMOUI](https://esoui.com). It combines fast local static rule checks (Lua, XML/XSD, DDS textures, Addon Manifests) with an optional local **Ollama** AI code review and generates compact, ready-to-post ESOUI BBCode reports.

---

## Features

- **MMOUI v4 `filelist.json` Integration (with 15-min RAM & Disk Cache)**
  - **`last <spec | query>`**: Fetches the top 200 live updated add-ons sorted by `lastUpdate` — supports numeric ranks/ranges (`last 5`, `last 1-5 8 10-12`) **and** instant filtering within the latest 200 updates (`last SimpleDPS`, `last dep LibAddonMenu-2.0`, `last author Baertram`, `last api !101051`; auto-checks a single match or prompts when multiple match).
  - **`search <q1, q2>`**: Searches live add-ons by title, author, or ID (with 3-stage `+` regex/literal/wildcard fallback).
  - **`search dep <d1, d2>`**: Finds all add-ons depending on specific libraries (e.g. `search dep LibAddonMenu-2.0`).
  - **`search author <a1, a2>`**: Filters add-ons by author name(s) (e.g. `search author Baertram`).
  - **`search api <v1, !v2>`**: Filters add-ons by supported API version or negated API version to find outdated add-ons (e.g. `search api 101051`, `search api !101051`).
  - **`dl <spec>` & ESOUI URLs**: Supports single IDs, lists, and ranges (`dl 5026`, `dl 630 3586`, `dl 630-632`), displays primary add-on metadata, and downloads the archive(s).
  - **Automatic Dependency Resolution & Caching**:
    - Automatically downloads and extracts missing `DependsOn` / `OptionalDependsOn` / `PCDependsOn` libraries from ESOUI into `Cache/AddOns/_extracted/` (prioritizing standalone entries, skipping *Outdated & Discontinued* packages, embedded sub-libraries in `EXCLUDED_EMBEDDED_DEPENDENCY_ADDONS`, and console-only subfolders like `Console/`, `XB1/`, `Playstation/`).
    - Scans each dependency once per session (with SHA-256 disk caching in `Cache/dependency_globals_cache.json`) to resolve cross-addon globals without false positives.
  - **Rich Terminal Highlights & Multi-Add-on Summary**:
    - Clickable OSC 8 terminal hyperlinks on add-on IDs, local ZIP archives, and generated report files.
    - Color-coded primary `APIVersion` tokens relative to the live API (**Red** = older, **Green** = current live API, **White** = newer/PTS).
    - Add-ons in the **Discontinued & Outdated** category (`categoryId: 157`) are highlighted in **Red** with a `✖` prefix.
    - Inline finding badges (`✅ Clean`, `📋 <manifest>`, `❌ <important>`, `💡 <best-practice>`) and a clickable numbered summary table when checking multiple add-ons.
  - **Persistent Repeat History (`Cache/cmd_history.json`) & Duplicate Check Guard**:
    - **`repeat`**, **`repeat dl`**, and **`repeat search`** persist across terminal sessions (`clear` commands are excluded).
    - Prompts for confirmation (`y/n`) before re-running the exact same check command back-to-back (and automatically forces fresh downloads on confirmation).
  - **`force ` prefix**: Bypasses both the `Cache/filelist.json` TTL cache and today's downloaded ZIP cache (e.g. `force last 1-3`, `force dl 5026`, `force repeat`).
  - **`bpglobal` CLI Toggle**: Toggles the verbose *"Global variable used multiple times w/o a local reference"* report section on/off (`OFF` by default).
  - **Windows Multi-File Drag & Drop**: Dropping multiple `.zip` and `.txt` batch files onto the terminal window automatically runs all `.zip` archives first, followed by `.txt` batch lists.

- **Static Code & Archive Analysis**
  - **ZIP Structure & Asset Audit**:
    - Flags hidden/dev folders (`.git`, `.github`, `.idea`, `.vs`), OS junk (`__MACOSX`, `Thumbs.db`, `.DS_Store`), blocked executables, and unreferenced files.
    - Verifies root and bundled sub-addon folder-to-manifest naming (`Wrong addon zip`) and warns when a ZIP contains multiple top-level folders (`Check addon zip`).
    - Inspects `.dds` texture headers for valid dimensions (width & height divisible by 4) and recommends `DXT5` or `DXT3` compression over `DXT1` / uncompressed RGBA.
    - Detects legacy `.font` files and recommends migrating to `.slug` files.
  - **Lua Static Rules**:
    - **Global Scope & Naming Hygiene**: Detects missing `local` declarations (including multi-line, semicolon-chained, and inline closure variables), multiple global addon tables, leaked global functions (respecting forward declarations like `local fnA, fnB`), vanilla ESO function/method/dialog overrides (`ZO_*`, ZOs object instances, and uncopied `ESO_Dialogs` entries -> `ZO_PreHook` / `ZO_PostHook` / `SecurePostHook`, while allowing `ZO_DeepTableCopy`/`ZO_ShallowTableCopy` custom dialogs), and non-unique / too short global names (`< 6` chars or not anchored/acronym-matched to the add-on name).
    - **Cross-Add-on Mutation Protection**: Flags direct modifications of another add-on's global table or methods (`Other addon data changed - NEVER do that w/o asking the author first!`) while allowing read-only access and local shadowing.
    - **Single-File Strict-Local Detection**: Detects single-file add-ons without `Bindings.xml`, XML global usage, or public API methods (`get*`, `set*`, `is*`, etc.) and instructs keeping everything strictly `local`.
    - **`EVENT_ADD_ON_LOADED` Lifecycle & Call-Graph Validation**:
      - Verifies matching `RegisterForEvent` / `UnregisterForEvent` namespaces across files (resolving local aliases, table fields, concatenations, and callback `eventCode` variables), callback `addonName` parameter presence, and case-sensitive comparison against the owning add-on/sub-addon manifest name.
      - Tracks the add-on-wide call graph starting from `EVENT_ADD_ON_LOADED` and `EVENT_ADDONS_LOADED` (including follow-up functions and nested event/callback handlers) and flags `RegisterForEvent` / `CALLBACK_MANAGER:RegisterCallback` calls executed outside that load chain.
    - **SavedVariables Validation**: Flags deprecated `ZO_SavedVars:NewCharacter*` methods (except `NewCharacterIdSettings`), mismatches between `ZO_SavedVars` table names and manifest `## SavedVariables:`, scope-aware writes to another add-on's SavedVariables (`SV of other addon changed - NEVER do that w/o asking the author first!`, while allowing read-only access), and missing server-scoping (`GetWorldName()` / `NA` / `EU` / `PTS`) on account-wide SavedVariables.
    - **ESO Event Filters (`RegisterForEvent` / `AddFilterForEvent`)**: Syncs filter mappings from the ESOUI Wiki and flags missing event filters or redundant Lua-side parameter/unit-tag checks in event callbacks.
    - **Inventory Context Menu Hook Check**: Flags manual `ZO_PreHook` / `SecurePostHook` / overrides on `ZO_InventorySlot_ShowContextMenu` and recommends `LibCustomMenu:RegisterContextMenu`.
    - **LibGroupBroadcast ID Conflict Check**: Validates `DeclareProtocol` and `DeclareCustomEvent` IDs against the live ESOUI Wiki `LibGroupBroadcast_IDs` table.
    - **Deprecated APIs & AI Code Hints**: Flags deprecated `LibStub` (outside excluded compatibility helpers), missing `local` aliases for addon tables, defensive `pcall()` wrappers, and unnecessary existence checks on documented ESO globals.
  - **Manifest Validation (`.addon` / `.txt`)**:
    - Checks line byte length (`<= 301` bytes), folder-to-manifest name matching, `APIVersion` currency, `SavedVariables` uniqueness/length (`>= 6` chars and anchored to the add-on/global table name), `SavedVariablesPerCharacter` misuse, and duplicate `.addon` + `.txt` manifests.
    - Validates `DependsOn` / `PCDependsOn` against live `addOnVersion` values in the v4 `filelist.json` (separating missing `>=` on versioned libraries as **Important review items** from outdated `>=` minimums as **Best practices**, with inline `[current]` / `[AddOnVersion unknown]` annotations).
    - Flags hardcoded 2-letter language files (e.g. `lang/en.lua`, `lang/es.lua`) when no dynamic `$(language)` placeholder is present.
  - **XML & XSD Schema Validation**:
    - Validates UI XML and `Bindings.xml` against local XSD schemas (via `lxml`), groups repetitive XSD diagnostics cleanly per XML element, resolves `$(parent)` and template control inheritance in the RAM index, and detects inline Lua global leaks inside XML event handlers with exact line numbers.

- **Compact Grouped ESOUI BBCode Report (9,999-Char & 50-Smilie Safe)**
  - Suppresses all `PASS` noise; displays a nested `[SIZE="2"]` archive tree at the top marking detected manifests with `[MANIFEST]` and files with important findings with `:mad:`.
  - Organizes findings under **Important review items** (`ZIP Archive`, `Manifest (.addon / .txt)`, `Lua Files`, `XML Files`) and **Best practices** with collapsible `[spoiler][SIZE="2"]...[/SIZE][/spoiler]` blocks.
  - Enforces vBulletin's **50-smilie limit** (`:mad:` -> `[!]`) and **9,999-character** post limit: automatically compacts verbose sections or splits oversized reports cleanly across multiple balanced BBCode posts (`_part1.txt`, `_part2.txt`, ...).
---

## Project Structure

```text
ESOUI_AddonCodeChecker/
├── esoui_codecheck.py                  # Cross-platform CLI entry point (Windows, macOS, Linux)
├── esoui_codecheck.cmd                 # Optional Windows launcher script
├── smoke_test.py                       # Offline unit & smoke test suite (46 tests)
├── smoketest.cmd                       # Optional Windows launcher for smoke_test.py
├── add_input/
│   ├── esoui_rules_bestpractice.py     # Custom AI review prompt rules
│   ├── eso_undocumented_globals.lua    # Optional list of undocumented ESO C/Lua globals
│   ├── wiki_event_filters.json         # Cached ESOUI Wiki AddFilterForEvent mappings
│   ├── LibGroupBroadcast_IDs.txt       # Offline fallback table for LibGroupBroadcast IDs
│   └── _XSD/                           # ESO UI & Bindings XSD schema files
└── src/
    ├── __init__.py
    ├── esoui_config.py                 # Paths, file whitelists, URLs, Ollama & ANSI UI settings
    ├── esoui_filelist_search.py        # MMOUI v4 filelist.json cache, DependsOn version lookup & search
    ├── esoui_ram_index.py              # In-memory ESO API dictionary, XML control resolver & dependency cache
    ├── esoui_download_io.py            # Authorized HTTP downloader, CLI input (with ESC support) & cleanup
    ├── esoui_lua_analyzer.py           # Lua lexer & static rule checks (globals, call-graph, event filters, LGB IDs)
    ├── esoui_manifest_xml_analyzer.py  # Manifest (.addon/.txt) & XML/XSD checks
    └── esoui_ai_and_report.py          # ZIP/DDS audit, chunked Ollama review & multi-post BBCode report renderer
```

---

## Requirements & Setup

1. **Python 3.10+** (works on Windows, macOS, and Linux).
2. **Optional Python packages** (for XSD validation and local AI review):
   ```bash
   pip install lxml ollama
   ```
3. **Configuration (`src/esoui_config.py`)**:
   - Adjust `ESO_LIVE_SOURCE_DIR`, `ESO_API_DOC_FILE`, and `ESO_ADDONS_DIR` to match your local ESO installation paths on your operating system.
   - Optionally configure `MODEL_NAME`, `OLLAMA_HOST`, and `ESOUI_UPLOAD_RULES_URL`.

---

## Local AI Setup (Ollama)

The add-on checker can use a local **Ollama** LLM (default: `qwen2.5-coder:14b`) to semantically review files containing unverified globals or valid XML structures without sending any add-on code to external cloud services (large Lua files are automatically split into scope-safe chunks, and AI review can be aborted anytime with `ESC`).

### 1. Install Ollama (Windows, macOS, or Linux)
- **Windows / macOS**: Download and run the installer from [ollama.com](https://ollama.com).
  - *Optional (Windows custom installation directory, e.g. `D:\Ollama`)*: Open a terminal in your Downloads folder and run:
    ```powershell
    .\OllamaSetup.exe /DIR="D:\Ollama"
    ```
- **Linux**: Install via the official install script from [ollama.com](https://ollama.com).
- **Optional custom model storage directory**: Before pulling models, set the `OLLAMA_MODELS` environment variable on any OS to store large model files on a separate drive/partition (e.g. `D:\OllamaModels` on Windows or `/mnt/models/ollama` on Linux/macOS).

### 2. Download & Verify the Default Model (`qwen2.5-coder:14b`)
Open a **new** terminal window (so updated `PATH` and `OLLAMA_MODELS` variables are active) and pull/test the default coding model:
```bash
ollama run qwen2.5-coder:14b
```
Once the download finishes and the model responds, exit the interactive prompt with `/bye`.

### 3. Configure `src/esoui_config.py` & Everyday Behavior
- In `src/esoui_config.py`, verify or adjust the AI settings if needed:
  - `MODEL_NAME = "qwen2.5-coder:14b"`
  - `OLLAMA_HOST = "http://localhost:11434"`
  - `AI_NUM_CTX = 32768`
- **Automatic Handling**: When an add-on requires an AI review, `esoui_codecheck.py` automatically checks whether the Ollama server is running, starts `ollama serve` in the background if needed, and verifies that the configured model is available locally. If Ollama is not installed, the checker falls back cleanly to static RAM-tracker reporting.

---

## Usage

The tool runs cross-platform on **Windows, macOS, and Linux**:

```bash
python esoui_codecheck.py
```
*(On Windows, you can also double-click `esoui_codecheck.cmd`.)*

### Supported Interactive & `.txt` Batch Commands

| Command | Example | Description |
| :--- | :--- | :--- |
| `dl <spec>` | `dl 5026` / `dl 630 3586` / `dl 630-632` | Lookup metadata & check add-on(s) by ESOUI ID |
| `<ESOUI URL>` | `https://esoui.com` | Download & check add-on from ESOUI URL |
| `last <spec \| query>` | `last 1-5 8 10-12` / `last author Baertram` | Check top 200 live updated add-ons by rank or search filter |
| `search <terms>` | `search LibAddonMenu, Master Merchant` | Search live add-ons by title, author, or ID |
| `search dep <terms>` | `search dep LibAddonMenu-2.0` | Search live add-ons by dependency |
| `search author <terms>` | `search author Baertram` | Search live add-ons by author |
| `search api <ver>` | `search api 101051` / `search api !101051` | Search live add-ons by API version (or missing version) |
| `repeat` / `repeat dl` / `repeat search` | `repeat search` / `force repeat` | Repeat last check, `dl`, or `search` command (persisted) |
| `force <cmd>` | `force last 1-3` | Bypass `filelist.json` and ZIP caches |
| `bpglobal` | `bpglobal` | Toggle repeated global variable best-practice section (`ON`/`OFF`) |
| `clear <target>` | `clear cache` / `clear zips 261115` | Clean up local cache, ZIPs, or reports |
| `<path.zip>` / `<list.txt>` | `batch_list.txt` | Check a local ZIP archive or run a batch list |

### Running the Smoke Tests

```bash
python smoke_test.py
```
