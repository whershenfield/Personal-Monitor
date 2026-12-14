# Settings for the Daily Market Review. Optional settings not listed here
# are described in the README.

# ---------------------------------------------------------------------------
# Keys and email. Leave these blank: GitHub Actions fills them in from the
# repository's secrets. Never put real keys or passwords in this file.
# ---------------------------------------------------------------------------
OPENROUTER_API_KEY = ""
GROQ_API_KEY = ""
TAVILY_API_KEY = ""
GIST_ID = ""
GIST_TOKEN = ""

EMAIL_SENDER = ""
EMAIL_PASSWORD = ""
EMAIL_RECIPIENT = []

# ---------------------------------------------------------------------------
# AI model that writes the commentary. Each run picks the highest-scoring
# free model on OpenRouter, using the benchmark scores OpenRouter publishes,
# with the next best lined up behind it. The email footer credits whichever
# model wrote each part.
# ---------------------------------------------------------------------------
AI_AUTO_PICK = True
AI_AUTO_PICK_COUNT = 3  # How many top-ranked free models to try, best first
# Or "finance_and_accounting_index" to rank on finance and accounting tasks.
AI_RANK_BY = "intelligence_index"

# Used if none of the free OpenRouter models answers, or if the ranking
# can't be fetched.
AI_FALLBACK_MODELS = [
    {"provider": "groq", "model": "openai/gpt-oss-120b", "name": "gpt-oss"},
]

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
REPORT_AUTHOR = "Will Hershenfield"  # Shown as "Prepared by ..." next to the date

# Days of history in the Treasury yields chart. It can go back no further
# than January 1 of the previous year.
RATES_CHART_DAYS = 90

INDICES = ["^GSPC", "^IXIC", "^RUT", "^DJI", "EFA", "^GSPTSE"]
TICKERS = ["EL.PA", "SPGI"]  # Each gets a company-by-company review

# ---------------------------------------------------------------------------
# Model portfolios, shown under "Portfolio Movements"
# ---------------------------------------------------------------------------
PORTFOLIO_TITLE = "Factor Strategy (Current)"
PORTFOLIO = ["CAUS.TO", "CALV.TO", "VCN.TO", "CADE.TO"]
PORTFOLIO_WEIGHTS = {"CAUS.TO": 0.35, "CALV.TO": 0.15, "VCN.TO": 0.20, "CADE.TO": 0.30}

GROWTH_PORTFOLIO_TITLE = "Growth Strategy"
GROWTH_PORTFOLIO = ["QQC.TO", "ZUQ.TO", "VGG.TO", "VCN.TO", "ZEA.TO"]
GROWTH_PORTFOLIO_WEIGHTS = {"QQC.TO": 0.5/3, "ZUQ.TO": 0.5/3, "VGG.TO": 0.5/3, "VCN.TO": 0.20, "ZEA.TO": 0.30}

PASSIVE_PORTFOLIO_TITLE = "Passive Core"
PASSIVE_PORTFOLIO = ["ZSP.TO", "VCN.TO", "ZEA.TO"]
PASSIVE_PORTFOLIO_WEIGHTS = {"ZSP.TO": 0.50, "VCN.TO": 0.20, "ZEA.TO": 0.30}

# Side-by-side comparison, with no weights. Leave as [] to hide it.
CANADIAN_COMPARISON_TITLE = "Canadian Equity: Passive vs. Factor"
CANADIAN_COMPARISON = ["VCN.TO", "CACE.TO"]
