// Public settings for the web app. Nothing secret belongs in this file.
window.KICKOFF_CONFIG = {
  // Public half of vapid_keys.json (the private half stays on the server / GitHub secret).
  VAPID_PUBLIC_KEY: "BCT41BG60OCxECunY3aHkUu6YcynXYEzjF8i8u-F5rna9IBEXBR3p62RMh_pIba727lHrQtxAn6zfE0jxZCE_6w",

  // Where the app saves "this phone wants alerts for these clubs".
  // Local test: dev_server.py handles /api/subscribe.
  // Online: replace with your Google Apps Script web app URL (see apps_script/Code.gs).
  // Local test with dev_server.py: change back to "/api/subscribe".
  SUBSCRIBE_URL: "https://script.google.com/macros/s/AKfycbyAWXeDDIE5EhxAVwaYK3QjFMOyEfzHMEwlDn7MYqaJDaOKMG2pRGAYDdqmlepitRjZqA/exec",

  // "Tonton di" per competition, shown on match cards. Only fill in what you've
  // verified for Indonesia this season; leave a competition out to hide the tag.
  // EPL 2025/26–2027/28 rights: EMTEK group (Vidio). Check others before adding.
  BROADCASTERS: {
    EPL: "Vidio",
  },

  // Approved nobar from the finder (nobar tab of the same public sheet). Rows show once
  // their "Approved" box is ticked.
  NOBAR_CSV:
    "https://docs.google.com/spreadsheets/d/1BhPU_hskjdgmuSHBcmoPhGxtUscpRLCRed_DITIIOq4/gviz/tq?tqx=out:csv&headers=1&sheet=nobar",

  // The finder's run log (shows "last checked" in the Nobar tab).
  NOBAR_META_CSV:
    "https://docs.google.com/spreadsheets/d/1BhPU_hskjdgmuSHBcmoPhGxtUscpRLCRed_DITIIOq4/gviz/tq?tqx=out:csv&headers=0&sheet=nobar_meta",

  // Fixtures written by scraper.py (sheet is "anyone with the link can view").
  FIXTURES_CSV:
    "https://docs.google.com/spreadsheets/d/1BhPU_hskjdgmuSHBcmoPhGxtUscpRLCRed_DITIIOq4/gviz/tq?tqx=out:csv&sheet=Sheet1",
};
