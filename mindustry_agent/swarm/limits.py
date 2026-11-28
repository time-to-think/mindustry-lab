"""Technical bounds shared by proposal/message parsers and output schemas."""
# 120 seconds at the server's nominal 60 ticks/s. The observed 83.76-second
# combat -> production -> commander chain leaves 36.24 seconds for transport/jitter.
# Fixed, capped from the actual observation: no adaptive renewal or tick rebasing.
PROPOSAL_TTL_TICKS = 7200
MAX_TECHNICAL_TTL_TICKS = 7200
