"""Interest topics that literal phrase matching never hits (1.14). Stdlib only.

interests.json asks for "AI model release" and "price performance", and nobody writes those
words: seven such phrases matched 0 of 693 fresh articles. A launch is "Google ships Gemini 4
Neon" and a price story says "$2/1M input tokens" or "76x cheaper", so these shapes add the
topic. They only surface such news; they don't compare one model with another.
"""

import re

# The first of these that is in the reader's topics is the one added.
RELEASE_TOPICS = ("AI model release", "model release")
PRICE_TOPICS = ("price performance", "affordable AI")
PRICE_WINDOW_CHARS = 600

_FAMILY = (r"(?:GPT|Claude(?: (?:Opus|Sonnet|Haiku|Fable|Mythos))?|Gemini|Llama|Qwen|DeepSeek|"
           r"Deepseek|MiniMax|Kimi|GLM|Mistral(?: (?:Large|Medium|Small))?|Mixtral|Grok|Gemma|Phi|"
           r"Nemotron|Opus|Sonnet|Haiku|Fable|Mythos|Veo|Sora|Imagen|INTELLECT)")
_NAME = _FAMILY + r"[- ]?[VvKkMm]?\d+(?:\.\d+)*(?!\w)"
_NAME_RE = re.compile(r"\b" + _NAME)
# A model named as the tool something ELSE was built with is not a release.
_USED_RE = re.compile(r"\b(?:with|using|on|powered by|built (?:on|with)|trained on|than)\s+" + _NAME)
# Kinds of model that only AI has …
_NOUN_RE = re.compile(
    r"(?i:\b(?:(?:open[- ]weights?|open[- ]source|open(?= \d+(?:\.\d+)?[BT]\b)|frontier|reasoning|"
    r"coding|multimodal|image|image[- ]generation|speech|voice|video|agent|decision(?:-scoring)?|AI|"
    r"language|MoE|parameter)[- ]+(?:[\w.-]+ ){0,2}?models?\b))")
# … while "three new EV models" or "two new camera models" need an AI word in the headline.
_NEW_MODELS_RE = re.compile(r"(?i:\bnew (?:[\w-]+ ){0,2}?models\b)")
_AI_WORD_RE = re.compile(r"\b(?:AI|LLMs?|OpenAI|Anthropic|DeepMind)\b|\b" + _NAME)
_VERB_RE = re.compile(
    r"(?i:\b(?:launches|launched|releases|released|unveils|unveiled|introduces|introducing|"
    r"announces|announced|debuts|debuted|ships|shipped|open[- ]sources)\b)")
# "Claude Haiku 5.5", "GPT-6.1 Terra": a title that is only a model name is its launch post.
# Only variant names may follow, so "Fable 5 Delayed" or "GPT-5 Retirement" are not launches.
_VARIANT = (r"(?:Sol|Luna|Terra|Astra|Pro|Flash|Mini|mini|Nano|nano|Max|Large|Medium|Small|Lite|"
            r"Turbo|Instant|Thinking|Preview|Codex|Cyber|Spark|Argon|Carbon|Neon|Helium|Hydrogen|"
            r"Titanium|Omni|Coder|Opus|Sonnet|Haiku)")
_BARE_RE = re.compile(r"^" + _NAME + r"(?:(?:[- ]| and )" + _VARIANT + r"\b){0,3}$")
_NEAR_CHARS = 70        # the model must be near the verb: "launched GPU rentals … run models"

_CONTEXT_RE = re.compile(
    r"\b(?:LLMs?|AI models?|language models?|frontier models?|open[- ]?weights?|API|GPT|ChatGPT|"
    r"Claude|Gemini|DeepSeek|MiniMax|Qwen|Kimi|Mistral|Grok|Codex|inference|tokens?)\b",
    re.I)
_PRICE_RE = re.compile("|".join([
    r"\$\d+(?:\.\d+)?\s*/\s*\$\d+(?:\.\d+)?",
    r"\bper (?:million|1M) (?:input |output |cached )?tokens?\b",
    r"\$\d+(?:\.\d+)?\s*(?:/|per )\s*(?:M|1M|Mtok)\b",
    r"\b\d+(?:\.\d+)?\s*(?:x|×|times) (?:cheaper|less expensive|lower[- ]cost)\b",
    r"\b\d+(?:\.\d+)?\s*(?:%|percent) (?:cheaper|less expensive|lower (?:cost|price))\b",
    r"\bprice[- /](?:to[- ])?performance\b", r"\bperformance[- ]per[- ](?:dollar|watt)\b",
    r"\bcost[- ]per[- ](?:task|token|run|query)\b",
    r"\b(?:cuts?|cutting|slash(?:es|ed|ing)?|lowers?|lowering|reduc(?:es|ed|ing)|"
    r"halv(?:es|ed|ing))\b[^.]{0,30}\b(?:API |token )?(?:prices?|pricing)\b",
    r"\b(?:prices?|pricing) (?:cuts?|drops?|reductions?|war)\b",
    r"\bat (?:the )?same price\b", r"\b(?:half|a third of|a fraction of) the (?:price|cost)\b",
    r"\bcheap(?:er|est) (?:AI |open[- ]\w+ )?models?\b",
    r"\bcheaper than (?:GPT|Claude|Gemini|OpenAI|Anthropic)\b",
    r"\bdiscounts? (?:of )?up to \d+",
]), re.I)


def _plain(text) -> str:
    """OpenAI writes model names with a non-breaking hyphen (GPT‑6.3)."""
    return (str(text or "").replace("\u2010", "-").replace("\u2011", "-")
            .replace("\u00a0", " ").strip())


def is_model_release(title: str) -> bool:
    title = _plain(title)
    if _BARE_RE.match(title):
        return True
    ai_headline = bool(_AI_WORD_RE.search(title))
    title = _USED_RE.sub(" ", title)
    verbs = [m.span() for m in _VERB_RE.finditer(title)]
    if not verbs:
        return False
    things = [m.span() for m in _NOUN_RE.finditer(title)] + [m.span() for m in _NAME_RE.finditer(title)]
    if ai_headline:
        things += [m.span() for m in _NEW_MODELS_RE.finditer(title)]
    if re.search(r"\b(?:DeepSeek|Deepseek|MiniMax|Kimi)\b", title):     # "DeepSeek releases V4.2"
        things += [m.span() for m in re.finditer(r"\b[VMK]\d+(?:\.\d+)?(?!\w)", title)]
    return any(max(a - d, c - b) <= _NEAR_CHARS for a, b in verbs for c, d in things)


def is_price_news(title: str, content: str) -> bool:
    text = _plain(title) + " . " + _plain(content)[:PRICE_WINDOW_CHARS]
    return bool(_PRICE_RE.search(text) and _CONTEXT_RE.search(text))


def signal_topics(article: dict, topics: list) -> set:
    """The reader's own topic names that this article matches by shape rather than wording."""
    out = set()
    release = next((t for t in RELEASE_TOPICS if t in topics), None)
    if release and is_model_release(article.get("title", "")):
        out.add(release)
    price = next((t for t in PRICE_TOPICS if t in topics), None)
    if price and is_price_news(article.get("title", ""), article.get("content", "")):
        out.add(price)
    return out
