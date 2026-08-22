// Profile prefs for the paxmod VM test harness (throwaway profiles).
// Keep in sync with README's about:config table where applicable.

// --- required by paxmod (unsigned + API experiments) ---
user_pref("xpinstall.signatures.required", false);
user_pref("extensions.experiments.enabled", true);
// defensive: MV2 is on its way out; make intent explicit
user_pref("extensions.manifestV2.enabled", true);
// allow sideloaded/unsigned scopes to auto-enable (fallback install path)
user_pref("extensions.autoDisableScopes", 0);

// --- tab strip environment under test ---
user_pref("browser.tabs.groups.enabled", false);
user_pref("sidebar.verticalTabs", false);

// --- automation (marionette chrome scope) ---
user_pref("marionette.port", 2828);
user_pref("remote.system-access-check.enabled", false);

// --- paxmod console.warn diagnostics -> firefox stdout log ---
user_pref("devtools.console.stdout.chrome", true);
user_pref("browser.dom.window.dump.enabled", true);

// --- determinism: no updates / first-run noise / dialogs ---
user_pref("app.update.disabledForTesting", true);
user_pref("app.update.auto", false);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage", "about:blank");
user_pref("browser.startup.page", 0);
user_pref("browser.aboutwelcome.enabled", false);
user_pref("app.normandy.enabled", false);
user_pref("app.normandy.first_run", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("browser.warnOnQuit", false);
user_pref("browser.tabs.warnOnClose", false);
user_pref("browser.tabs.warnOnCloseOtherTabs", false);
user_pref("browser.uitour.enabled", false);
user_pref("browser.newtabpage.enabled", false);

// --- keep CSS px == X11 px so xdotool coordinate math is exact ---
user_pref("layout.css.devPixelsPerPx", "1.0");
// software rendering: stable under Xvfb
user_pref("gfx.webrender.software", true);
