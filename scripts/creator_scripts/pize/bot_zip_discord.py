"""Get the script zip from Pize's Discord bot, the way a member does it by hand -- no bot token, just the logged-in browser.

The bot keeps a panel in the download channel ("Funscript Download Center"). Pressing its "Download Funscript" button
answers with a panel only you can see (tiers, months, "All", "Clear", a download button, "Search"); pressing "All" turns it
into "Click the link to download" with a plain https link to the zip of every script (dl.aly0.xyz/download/<token>/
funscripts_all.zip, short-lived). Observed live 2026-12-15. The link is read from the panel and fetched directly
(bot_zip_import.download_zip), so Discord's "Potential Dangerous Download -> Continue to download" box, which only
appears when the link is clicked inside Discord, never comes up.

Two button presses per run; the importer leaves everything it already has untouched, so taking all scripts every time
costs one ~25 MB download and catches scripts the bot changed in older months too.
"""
import re
import time

DOWNLOAD_BUTTON = 'Download Funscript'     # the panel's button
ALL_BUTTON = 'All'                         # in the answer: every tier, every month
ZIP_LINK = re.compile(r'^https://[^/\s]+/download/[^/\s]+/[^/\s]+\.zip$')
WAIT_SECONDS = 30                          # for the bot to answer each press
PANEL_WAIT_SECONDS = 15                    # for the channel to show the bot's panel

_LAST_MESSAGE_LINKS = r"""
const lis = document.querySelectorAll('[data-list-id="chat-messages"] li[id^="chat-messages-"]');
const li = lis[lis.length - 1];
return li ? Array.from(li.querySelectorAll('a[href]')).map(a => a.href) : [];
"""


def _click(driver, element) -> None:
    # Buttons low in the channel sit under the message box: bring them to the middle first (a plain click was intercepted).
    driver.execute_script('arguments[0].scrollIntoView({block: "center"})', element)
    time.sleep(0.5)
    element.click()


def _last_message_button(driver, label: str):
    from selenium.webdriver.common.by import By
    rows = driver.find_elements(By.CSS_SELECTOR, '[data-list-id="chat-messages"] li[id^="chat-messages-"]')
    if not rows:
        return None
    hits = [b for b in rows[-1].find_elements(By.TAG_NAME, 'button') if (b.text or '').strip() == label]
    return hits[-1] if hits else None


def _wait(fn, seconds: float | None = None):
    deadline = time.time() + (WAIT_SECONDS if seconds is None else seconds)
    while time.time() < deadline:
        found = fn()
        if found:
            return found
        time.sleep(1)
    return None


def zip_link(creator_key: str, channel: str | None = None, say=print) -> str | None:
    """Press the bot's buttons in *creator_key*'s Discord channel and return the link to the zip of all scripts, or None
    (with the reason said) when the channel, the panel or the bot's answer did not come up."""
    import discord_browser as db
    from selenium.webdriver.common.by import By
    opened = db.open_channel(creator_key, channel=channel)
    if not opened:
        say('  [discord] the channel did not open -- no script zip this run')
        return None
    driver, _cfg = opened
    panel = _wait(lambda: driver.find_elements(By.XPATH, f'//button[normalize-space(.)="{DOWNLOAD_BUTTON}"]'), PANEL_WAIT_SECONDS)
    if not panel:
        db.capture_debug(driver, 'bot_zip_no_panel')
        say(f'  [discord] no "{DOWNLOAD_BUTTON}" button in the channel -- has the bot\'s panel moved?')
        return None
    _click(driver, panel[-1])
    every = _wait(lambda: _last_message_button(driver, ALL_BUTTON))
    if not every:
        db.capture_debug(driver, 'bot_zip_no_answer')
        say(f'  [discord] the bot did not answer "{DOWNLOAD_BUTTON}" with its selection panel')
        return None
    _click(driver, every)
    link = _wait(lambda: next((h for h in driver.execute_script(_LAST_MESSAGE_LINKS) or [] if ZIP_LINK.match(h)), None))
    if not link:
        db.capture_debug(driver, 'bot_zip_no_link')
        say('  [discord] the bot did not give a download link after "All"')
        return None
    say('  [discord] the bot gave the link to the zip of all scripts')
    return link
