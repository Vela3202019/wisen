import os
import time

# Days are decided in the machine's local time zone. Pin one that is not UTC, so a test that
# gets the day from the wrong zone fails whoever runs it and wherever.
os.environ["TZ"] = "America/Los_Angeles"
time.tzset()
