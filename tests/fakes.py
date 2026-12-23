"""Stand-in prompts: the real ones are not in git"""
from core.prompts import REQUIRED, SYSTEM_VARIABLES, Prompts

TEXTS = {
    key: " ".join([f"<{key}>", *(f"${name}" for name in sorted(variables))]) for key, variables in REQUIRED.items()
}
TEXTS["system"] = " ".join(["<system>", *(f"${name}" for name in sorted(SYSTEM_VARIABLES))])
PROMPTS = Prompts(TEXTS)
