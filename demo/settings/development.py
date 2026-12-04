from .base import *
from .base import DATA_CORE, MY_INSIGHTS

DEBUG = True
WHITENOISE_AUTOREFRESH = True

# Your own PC (8-16 GB RAM) has more room than the 1 GB server base.py is tuned for.
# Rule of thumb: per user = 2-3x the data loaded; all users together <= half the RAM.
MY_INSIGHTS = MY_INSIGHTS | {"SESSION_MEMORY_MB": 512, "TOTAL_MEMORY_MB": 2048}
DATA_CORE = DATA_CORE | {"SESSION_MEMORY_MB": 512, "TOTAL_MEMORY_MB": 1024}
