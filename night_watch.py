"""
night_watch.py: stay awake through the match night and check for kickoffs every 5 minutes.

GitHub's own cron is "best effort" and often skips runs, so instead of being woken
44 times a night, this runs ONCE (started by .github/workflows/nightwatch.yml) and
loops until 05:05 WIB, calling send_alerts.main() each time. sent_log still stops
duplicates, so it is safe even if alerts.yml also runs.
"""
import logging
import time
from datetime import datetime, timedelta

import send_alerts

CHECK_EVERY_MIN = 5
MAX_RUNTIME_MIN = 345  # GitHub kills jobs at 360 min; leave a margin


def night_end(now):
    """05:05 WIB of the coming morning (or today's, if it's already after midnight)."""
    end = now.replace(hour=5, minute=5, second=0, microsecond=0)
    return end if now < end else end + timedelta(days=1)


def main():
    start = datetime.now(send_alerts.WIB)
    stop = min(night_end(start), start + timedelta(minutes=MAX_RUNTIME_MIN))
    if 5 <= start.hour < 16:
        logging.info("Daytime start, nothing to watch. Exiting.")
        return
    logging.info(f"Night watch from {start:%H:%M} until {stop:%d/%m %H:%M} WIB, every {CHECK_EVERY_MIN} min")
    errors = 0
    while datetime.now(send_alerts.WIB) < stop:
        try:
            send_alerts.main()
            errors = 0
        except SystemExit:
            raise  # e.g. no channel configured: stop, don't loop pointlessly
        except Exception as e:
            errors += 1
            logging.error(f"check failed ({errors} in a row): {type(e).__name__}: {e}")
            if errors >= 6:
                raise
        now = datetime.now(send_alerts.WIB)
        nxt = (now + timedelta(minutes=CHECK_EVERY_MIN)).replace(second=5, microsecond=0)
        nxt = nxt.replace(minute=(nxt.minute // CHECK_EVERY_MIN) * CHECK_EVERY_MIN)
        time.sleep(max(30, (min(nxt, stop) - now).total_seconds()))
    logging.info("Night watch finished.")


if __name__ == "__main__":
    main()
