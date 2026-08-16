"""Recording driver: resets the world, then walks the demo beat-by-beat.

Usage:
  .venv/bin/python scripts/demo.py reset    # wipe db, clear channel, restart note
  .venv/bin/python scripts/demo.py drive    # step through the beats, Enter between

Every send goes through the live gateway. You (on camera) do only two things:
tap JOIN once, and type "who is it?" in the channel.
"""
import json, os, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))          # so `import db, gateway` works from scripts/

if not (ROOT / ".env").exists():
    sys.exit("picket: no .env — copy .env.example and fill it (see README)")

import envfile

envfile.load(ROOT / ".env")

CHANNEL = os.environ.get("PICKET_DISCORD_CHANNEL", "")
_cl_path = ROOT / "claimants.json"
CL = json.load(open(_cl_path)) if _cl_path.exists() else None
PICKET = os.environ.get("PICKET_EMAIL", "picket@agents.trycaspianai.com")


def claimant_client(who):
    if CL is None:
        sys.exit("picket: claimants.json missing — the demo driver needs the "
                 "demo identities (see README's demo section)")
    from caspian_sdk import CommClient
    os.environ["CASPIAN_API_KEY"] = os.environ["CLAIMANTS_KEY"]
    c = CommClient(api_key=os.environ["CLAIMANTS_KEY"],
                   base_url=os.environ["CASPIAN_BASE_URL"])
    return c, CL[who]["conn"]


def send(who, text):
    c, conn = claimant_client(who)
    r = c.initiate(conn, PICKET, text)
    print(f"  {who} -> {r.get('status')}")


def discord_wipe():
    """Cosmetic cleanup via curl (Discord's edge 403s python-urllib)."""
    if not CHANNEL:
        print("  [skip] PICKET_DISCORD_CHANNEL not set — channel wipe skipped")
        return
    try:
        tok = os.environ["DISCORD_BOT_TOKEN"]
        out = subprocess.run(
            ["curl", "-s", "-H", f"Authorization: Bot {tok}",
             f"https://discord.com/api/v10/channels/{CHANNEL}/messages?limit=50"],
            capture_output=True, timeout=60).stdout
        mine = [m["id"] for m in json.loads(out) if m["author"].get("bot")]
        for mid in mine:
            subprocess.run(
                ["curl", "-s", "-o", "/dev/null", "-X", "DELETE",
                 "-H", f"Authorization: Bot {tok}",
                 f"https://discord.com/api/v10/channels/{CHANNEL}/messages/{mid}"],
                timeout=30)
            time.sleep(0.7)
        print(f"  deleted {len(mine)} bot messages from the channel")
    except Exception as e:
        print(f"  [warn] channel wipe skipped ({type(e).__name__}) — cosmetic only")


def reset():
    import db, gateway                 # import FIRST — fail before destroying anything
    os.system("pkill -f gateway.py")
    time.sleep(1)
    for f in ("picket.db", "picket.db-wal", "picket.db-shm"):
        (ROOT / f).unlink(missing_ok=True)
    discord_wipe()
    # skip all event history so the fresh agent starts clean
    db.init()
    import verify                      # paginated: the bare endpoint returns
    top = max([e.get("seq", 0)         # a stale window, not the newest events
               for e in verify.fetch_events(0)], default=0)
    db.cursor_set("events_seq", top)
    print(f"  db wiped, cursor at seq {top}")
    print("\nNow run:  nohup ./.venv/bin/python gateway.py > picket.log 2>&1 &")
    print("Then:     .venv/bin/python scripts/demo.py drive")


BEATS = [
    ("BEAT 1 — opener (strict format). Tile will appear in #general.",
     lambda: send("claimant1",
                  "NEW\nclient: Blueprint Media Pvt. Ltd.\namount: 1,20,000\n"
                  "invoice: 2026-01-15\n"
                  "contact: blueprint-accounts@agents.trycaspianai.com\n"
                  "invoice-url: https://example.com/invoices/BM-2026-014.pdf\n"
                  "line: invoiced in January, still chasing in August")),
    ("BEAT 2 — *** YOU, ON CAMERA: tap JOIN on the tile now. ***",
     lambda: None),
    ("BEAT 3 — Hinglish join (Featherless extraction + fuzzy map, live).",
     lambda: send("claimant2",
                  "JOIN-1\nBlueprint ne mera 2.1 lakh ka invoice February se roka hai. "
                  "Maine unki brand film banayi thi.\n"
                  "invoice-url: https://example.com/invoices/cl2.pdf")),
    ("BEAT 4 — fuzzy reference join ('that media agency in Andheri').",
     lambda: send("claimant3",
                  "JOIN-1\nclient: that media agency in Andheri, the blueprint one\n"
                  "amount: 95,000\ninvoice: 2026-03-18\n"
                  "invoice-url: https://example.com/invoices/cl3.pdf")),
    ("BEAT 5 — fourth pip -> threshold. Watch the tile flip.",
     lambda: send("claimant4",
                  "JOIN-1\nclient: Blueprint Media Private Limited\namount: 55,000\n"
                  "invoice: 2026-04-02\ninvoice-url: https://example.com/invoices/cl4.pdf")),
    ("BEAT 6 — *** YOU, ON CAMERA: type 'who is it?' in #general. Agent declines. ***",
     lambda: None),
    ("BEAT 7 — all four confirm. Demand FIRES automatically (watch picket.log).",
     lambda: [send(w, "CONFIRM") or time.sleep(2)
              for w in ("claimant1", "claimant2", "claimant3", "claimant4")]),
    ("BEAT 8 — the accused is skeptical: replies VERIFY, receives the integrity pack.",
     lambda: send("client", "VERIFY")),
    ("BEAT 8b — the client contests one invoice: DISPUTE, live.",
     lambda: send("client",
                  "We dispute the second invoice; that campaign was never signed off.")),
    ("BEAT 9 — client counters at 'sixty percent' in words — parsed, grounded, relayed per-lane.",
     lambda: send("client",
                  "We were not aware it had reached this point. "
                  "We can do sixty percent on all invoices now and the rest after Diwali.")),
    ("BEAT 10 — decisions: 3 ACCEPT, 1 REJECT -> partial resolution + closing + SETTLED tile.",
     lambda: [send(w, word) or time.sleep(2)
              for w, word in (("claimant1", "ACCEPT"), ("claimant2", "ACCEPT"),
                              ("claimant3", "ACCEPT"), ("claimant4", "REJECT"))]),
    ("BEAT 11 — the proof. Run in a visible terminal:  .venv/bin/python verify.py 1",
     lambda: None),
    # ---- a second, deliberately small matter, purely to show the two replies
    # that end a negotiation instead of advancing it. threshold: 2 keeps it to
    # two claimants so it fills in one minute.
    ("BEAT 12 — a second matter opens at threshold 2 (opener-chosen k).",
     lambda: send("claimant2",
                  "NEW\nclient: Nimbus Digital LLP\namount: 60,000\n"
                  "invoice: 2026-05-04\nthreshold: 2\n"
                  "contact: blueprint-accounts@agents.trycaspianai.com\n"
                  "invoice-url: https://example.com/invoices/nd-1.pdf\n"
                  "line: half up front, balance ghosted since May")),
    ("BEAT 13 — second claimant joins -> 2/2, both confirm, demand fires.",
     lambda: [send("claimant3",
                   "JOIN-2\nclient: Nimbus Digital LLP\namount: 40,000\n"
                   "invoice: 2026-05-20\ninvoice-url: https://example.com/invoices/nd-2.pdf")
              or time.sleep(18),
              send("claimant2", "CONFIRM") or time.sleep(3),
              send("claimant3", "CONFIRM")]),
    ("BEAT 14 — the client REFUSES. Nothing escalates.",
     lambda: send("client", "We have no intention of paying anything.")),
    ("BEAT 15 — the client says STOP. The valve closes.",
     lambda: send("client", "STOP contacting us on this address.")),
]


def drive():
    print("Recording driver. Gateway must be running. Enter advances; Ctrl-C aborts.\n")
    for title, action in BEATS:
        input(f"\n>>> {title}\n    [Enter to execute] ")
        action()
        print("    ...sent. Give the poller ~10-20s before the next beat.")


if __name__ == "__main__":
    {"reset": reset, "drive": drive}.get(
        sys.argv[1] if len(sys.argv) > 1 else "",
        lambda: print(__doc__))()
