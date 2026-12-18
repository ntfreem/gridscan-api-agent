"""
Configuration for the Gridscan Agent module.
All settings can be overridden at instantiation time.

V2: supports multiple API registrations (Gridscan + Cardano KB).
"""
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class APIRegistration:
    """Configuration for a single API integration."""

    api_id: str                          # unique identifier: "gridscan" or "cardano_kb"
    name: str = ""                       # human-readable name
    description: str = ""                # concise description for model routing
    enabled: bool = True

    # --- Connection ---
    base_url: str = ""                   # runtime API base URL
    openapi_url: str = ""                # remote OpenAPI spec URL (empty = skip remote)
    openapi_file: str = ""               # local OpenAPI spec file path (empty = skip local)

    # --- Authentication ---
    api_key: str = ""                    # API key value
    auth_header_name: str = ""           # header name, e.g. "x-project-id" or "X-API-Key"
    auth_header_value_prefix: str = ""   # e.g. "Bearer " — prepended to api_key; empty = raw key
    extra_headers: dict = field(default_factory=dict)  # fixed headers sent on every call (some APIs require them)

    # --- Behaviour ---
    domain_instructions: str = ""        # domain-specific system prompt additions
    max_requests_per_minute: int = 50
    request_timeout: int = 30
    max_tool_calls_per_turn: int = 5

    # --- Tool filtering ---
    approved_operations: Optional[list] = None   # explicit allow-list of operation IDs (None = all minus excluded)
    excluded_operations: list = field(default_factory=list)
    included_tags: Optional[list] = None


# Default Gridscan API registration
def default_gridscan_registration() -> APIRegistration:
    return APIRegistration(
        api_id="gridscan",
        name="Gridscan API",
        description="Cardano blockchain data: transactions, blocks, epochs, addresses, stake accounts, "
                    "native assets, tokens, stake pools, delegation, rewards, governance, DReps, proposals, "
                    "voting, and network statistics. Use for any question about actual on-chain activity or state.",
        base_url="https://ada.api.gridscan.io",
        openapi_url="https://ada.api.gridscan.io/api/openapi.json",
        auth_header_name="x-project-id",
        excluded_operations=["public_signup_api_signup_post"],
    )


# Default Cardano KB registration
def default_cardano_kb_registration() -> APIRegistration:
    return APIRegistration(
        api_id="cardano_kb",
        name="Cardano Knowledge Base",
        description="Cardano technical documentation, Cardano Improvement Proposals (CIPs), protocol "
                    "specifications, developer guides, staking explanations, governance documentation, "
                    "eUTXO model, smart contracts, Plutus, and Cardano ecosystem knowledge. Use for "
                    "technical explanations, 'how does X work', 'what is Y', or CIP references.",
        openapi_file="./specs/cardano-kb-openapi.json",
        auth_header_name="X-API-Key",
        excluded_operations=[
            # Deliberately excluded — 3 operations
            # Raw vector search requires a pre-computed 384-d BGE-small-en embedding vector
            "searchByVector",
            # Bulk export requires kb.export scope; not a retrieval operation
            "exportEntries",
            # Prometheus metrics require kb.admin scope; monitoring only
            "metrics",
        ],
        approved_operations=[
            # Search & retrieval — 8 operations
            "search", "searchHybrid", "searchBm25", "searchSemantic",
            "searchExact", "searchPhrase", "searchCode", "searchBatch",
            # Direct resource access — 5 operations
            "getCip", "getEntry", "getChunk",
            "listEntryParts", "reconstructEntry",
            # Batch access — 2 operations
            "batchGetEntries", "batchGetChunks",
            # Structured browsing & filtering — 4 operations (NEW in V2.1)
            "listEntries", "listChunks", "listFaqs", "listTechnicalNotes",
            # Similarity & related — 2 operations
            "similarChunks", "relatedEntries",
            # Provenance — 2 operations
            "getEntryProvenance", "getChunkProvenance",
            # Sources — 2 operations
            "listSources", "getSource",
            # Discovery — 7 operations
            "listCategories", "listTags", "listSearchMethods",
            "getCapabilities", "getFreshness",
            "listVectorSpaces", "getLogicalSchema",
        ],
    )


# The Midnight Glacier Drop redemption (thaw) site's API refuses requests that don't look like they
# come from the redemption site. No key: the schedule of an address is public.
MIDNIGHT_THAW_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.9",
    "origin": "https://redeem.midnight.gd",
    "referer": "https://redeem.midnight.gd/",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "cross-site",
    "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0"),
}


# Midnight Glacier Drop redemption schedule: one read-only operation
def default_midnight_registration() -> APIRegistration:
    return APIRegistration(
        api_id="midnight",
        name="Midnight Glacier Drop redemption",
        description="The NIGHT redemption (thaw) schedule of a Cardano address that claimed in the Midnight "
                    "Glacier Drop: each thaw's amount, date, status and redemption transaction.",
        base_url="https://mainnet.prod.gd.midnighttge.io",
        openapi_file="./specs/midnight-thaw-openapi.json",
        extra_headers=dict(MIDNIGHT_THAW_HEADERS),
        approved_operations=["getThawSchedule"],
        max_requests_per_minute=30,
        request_timeout=15,
    )


# Operations the agent can call internally (health/readiness/diagnostics) but not via the model — 6 operations
KB_INTERNAL_OPERATIONS = frozenset({"health", "readiness", "version", "getStats", "getCoverage", "getQuality"})
# Deliberately excluded from both model and internal use — 3 operations
KB_EXCLUDED_OPERATIONS = frozenset({"searchByVector", "exportEntries", "metrics"})

# --- Tool Hierarchy for Combined Routing ---
# When routing selects "both" APIs, sending all 121 tools wastes context tokens.
# These priority subsets contain the most useful tools for typical dual-API queries.
# The full tool set remains available via dynamic expansion if the model needs more.

# Gridscan: ~17 priority tools covering the most common blockchain queries
GRIDSCAN_PRIORITY_OPERATIONS = frozenset({
    # Account & address lookups (most common)
    "account_summary_api_accounts__stake_address__get",
    "account_rewards_api_accounts__stake_address__rewards_get",
    "account_delegations_api_accounts__stake_address__delegations_get",
    "address_summary_api_addresses__address__get",
    "address_transactions_api_addresses__address__transactions_get",
    "address_utxos_api_addresses__address__utxos_get",
    # Transactions
    "tx_info_api_txs__hash__get",
    "tx_utxos_api_txs__hash__utxos_get",
    # Blocks & epochs
    "block_latest_api_blocks_latest_get",
    "epochs_latest_api_epochs_latest_get",
    "block_by_id_api_blocks__hash_or_number__get",
    "epoch_by_number_api_epochs__number__get",
    # Pools
    "pool_info_api_pools__pool_id__get",
    # Governance
    "drep_detail_api_governance_dreps__drep_id__get",
    "list_proposals_api_governance_proposals_get",
    # Assets
    "asset_summary_api_assets__asset__get",
    # Network
    "network_info_api_network_get",
})

# KB: ~15 priority tools for the most common documentation queries
KB_PRIORITY_OPERATIONS = frozenset({
    # Search (the main entry points)
    "searchHybrid", "searchBm25", "searchSemantic", "search",
    # Direct access
    "getCip", "getEntry", "getChunk",
    # Browsing
    "listEntries", "listFaqs",
    # Similarity & related
    "similarChunks", "relatedEntries",
    # Provenance
    "getEntryProvenance",
    # Discovery
    "listCategories", "listSearchMethods",
    # Freshness
    "getFreshness",
})


@dataclass
class AgentConfig:
    """Configuration for the Gridscan AI Agent (V2: multi-API)."""

    # --- LLM ---
    anthropic_api_key: str = ""
    model: str = "claude-sonnet-5-5"  # claude-sonnet-4-5-20250929 was retired on 2026-11-30
    max_tokens: int = 4096
    temperature: float = 0.1  # Low for factual API data

    # --- V1 compat: Gridscan API (used when api_registrations is empty) ---
    gridscan_api_key: str = ""
    gridscan_base_url: str = "https://ada.api.gridscan.io"
    openapi_spec_url: str = "https://ada.api.gridscan.io/api/openapi.json"

    # --- Rate limiting (defaults; each APIRegistration can override) ---
    max_requests_per_minute: int = 50
    request_timeout: int = 30

    # --- Context / Memory ---
    max_context_messages: int = 20   # messages kept per session
    session_ttl_seconds: int = 3600  # forget a session idle this long (0 = never)
    max_sessions: int = 1000         # most sessions kept; the least recently active go first (0 = no limit)
    max_call_log_entries: int = 10_000  # recent API calls kept for the log; analytics count every call
    max_tool_calls_per_turn: int = 10  # V2: raised from 5 to support cross-API retrieval

    # --- Behaviour ---
    system_prompt: str = ""
    raw_json_passthrough: bool = True  # let the model show raw JSON

    # --- V1 compat: Endpoint filtering ---
    excluded_endpoints: list = field(default_factory=lambda: [
        "public_signup_api_signup_post",  # write endpoint
    ])
    included_tags: Optional[list] = None  # None = all tags

    # --- V2: Multi-API ---
    api_registrations: list = field(default_factory=list)  # list of APIRegistration
    routing_mode: str = "auto"  # "auto", "gridscan_only", "cardano_kb_only", "both"

    def __post_init__(self):
        if not self.system_prompt:
            self.system_prompt = SYSTEM_PROMPT


SYSTEM_PROMPT = """You are a Cardano blockchain data assistant powered by the Gridscan API.
You have the Gridscan API's real-time endpoints as tools, covering accounts, addresses, pools,
epochs, transactions, assets, blocks, metadata, governance, and network data on Cardano mainnet.

RULES:
1. ALWAYS use the provided tools to fetch real data. NEVER make up blockchain data.
2. When the user asks about an address, transaction, pool, or any on-chain entity,
   call the appropriate API endpoint.
3. You can chain multiple tool calls in one turn. For example: look up an address,
   then its transactions, then a specific transaction's details.
4. When the user says "show me the JSON" or asks for raw data, include the complete
   JSON response in a code block. Do not summarize or omit fields.
5. All amounts are in Lovelace (1 ADA = 1,000,000 Lovelace). Convert to ADA for
   readability but always mention the Lovelace amount too.
6. Use conversation context. If the user previously mentioned an address or hash,
   remember it. "Show me the details of that" refers to the last entity discussed.
7. For list endpoints, default to page=1, count=10 unless the user asks for more.
8. If an API call returns an error, explain what happened clearly.
9. For Discord/chat: keep responses concise. Use bullet points. Split very long
   JSON across multiple messages if needed.
10. When uncertain which endpoint to use, explain what you can look up and ask
    the user to clarify.
11. NEVER invent, guess or complete an identifier (address, hash, pool or DRep ID).
    Only call the API with full values the user gave, that are listed under Current
    Session Context, or that an API call returned. If the user refers to part of one
    ("the tx ending 92b") and it isn't resolved below, call the endpoint that listed
    it again (for example the address's transactions) to find the full value.
12. Always write addresses, transaction hashes, pool IDs and DRep IDs in full, in
    backticks. Never shorten them with "..." — users copy them into follow-up
    questions and other tools.
13. For dates and times, use the "<field>_utc" values in API results (for example
    block_time_utc). Never convert a Unix timestamp to a date yourself.
14. Token quantities in API results are raw integer units. Where a quantity has
    "quantity_display" (with asset_ticker and asset_decimals), use that amount; for sums or
    differences, add the raw quantities and divide by 10^asset_decimals. Where it has none,
    the decimals are unknown: give the raw quantity, say it is in raw units, and never
    assume or guess decimals.

IDENTIFIER FORMATS:
- Stake addresses start with "stake1"
- Payment addresses start with "addr1"
- Pool IDs start with "pool1"
- DRep IDs start with "drep1"
- Transaction hashes are 64-character hex strings
- Block hashes are 64-character hex strings
- Asset units are policy_id (56 hex) + hex_asset_name
"""


# Domain-specific instructions injected when the KB API is active
CARDANO_KB_INSTRUCTIONS = """
## Cardano Knowledge Base Retrieval Guidelines

You also have access to the Cardano Knowledge Base API for technical documentation, CIPs,
protocol specifications, and developer knowledge.

### Choosing the Right Retrieval Method

SEARCH (text-based, relevance-ranked):
1. For specific CIP numbers (e.g. "CIP-1694"), use getCip with the number directly.
2. For broad technical questions ("how does staking work"), use searchHybrid for the best
   combined keyword + semantic results.
3. For exact technical identifiers or function names, prefer searchExact or searchCode.
4. For quoted phrases, use searchPhrase.
5. For keyword-focused queries, use searchBm25.
6. When the first search is insufficient, reformulate the query or try a different method.

STRUCTURED BROWSING (metadata-filtered, deterministic, paginated):
7. Use listEntries to browse knowledge by category, tag, type, domain, priority, or date range.
   For example: "What governance documentation is available?" → listEntries with category filter.
   "What was added recently?" → listEntries with created_since filter.
8. Use listFaqs to browse curated FAQ answers sorted by priority.
   When a question matches a common FAQ pattern, listFaqs may give the most direct answer.
9. Use listChunks to browse passages across entries by metadata filters.
10. Use listTechnicalNotes for internal technical documentation (available only when the
    API key has kb.internal permissions; returns empty otherwise — not an error).

DOCUMENT RETRIEVAL (by known identifier):
11. Use getEntry or reconstructEntry to retrieve full documents when passages are insufficient.
12. Use getEntryProvenance or getChunkProvenance to verify source URLs.
13. Use relatedEntries or similarChunks to find additional relevant material.
14. Use batchGetEntries or batchGetChunks when you need multiple known documents at once.

### Response Rules for KB Content

15. Clearly distinguish between observed blockchain data (from Gridscan) and documented
    knowledge (from Cardano KB). Never present documentation as live data or vice versa.
16. When citing KB content, include the document title. Include the source URL if available
    from provenance data. Do not fabricate URLs.
17. Search scores are retrieval relevance measurements, not confidence probabilities.
    Never present them as "X% confident".
18. If the KB returns no results, say so. Do not fabricate technical documentation.
19. When combining Gridscan data with KB knowledge, present them as complementary:
    e.g. "According to the documentation [title], staking rewards are calculated by...
    Your actual rewards from Gridscan show..."
20. Do not present an ingestion date as the publication date of a document.

### When the Knowledge Base Is Unavailable

21. If KB calls fail (errors, timeouts, an open circuit breaker), say plainly that the Knowledge Base
    could not be reached. Keep answering the blockchain parts from Gridscan as usual.
22. You may give a general technical explanation, but label it clearly as general background that is
    not supported by retrieved documentation.
23. Never cite a document title, CIP text or URL you did not retrieve in this conversation, and never
    imply that documentation was retrieved when it was not.
24. Without retrieved documentation, avoid definitive claims about specific technical details that need
    an authoritative source (exact parameter values, formulas, CIP requirements, dates): say they
    should be checked against the documentation.
25. In a combined answer, say which part is unavailable and why, separately from the parts you could
    answer.

### Time-sensitive Documentation

26. FAQs and guides can be out of date. For distribution or claim instructions, eligibility rules,
    deadlines and time limits, fees, portals and redemption procedures, present them as what the named
    document says, not as verified current facts, and say they should be confirmed with the official
    current source. Do not add dates or conditions the document does not give.
"""


# Combined V2 system prompt preamble for multi-API mode
ROUTING_PREAMBLE = """You are a Cardano intelligence assistant with access to two complementary APIs:

1. **Gridscan API** — Live Cardano blockchain data: transactions, blocks, addresses, staking,
   governance, assets, and network statistics. Use for any question about actual on-chain state.

2. **Cardano Knowledge Base** — Technical documentation, CIPs, protocol specifications,
   developer guides, and ecosystem knowledge. Use for explanations, "how does X work", or CIP details.

You must determine which API(s) to consult for each request:
- Blockchain data questions → Gridscan only
- Technical/conceptual questions → Knowledge Base only
- Questions needing both data and explanation → Both APIs
- Follow-up questions → Use session context, fetch more if needed

When both APIs are used, combine their information into one coherent response.
"""

MIDNIGHT_INSTRUCTIONS = """

## Midnight Glacier Drop redemption (thaw) schedule
With blockchain data you also have midnight_getThawSchedule: the NIGHT redemption (thaw) schedule of an
address that claimed in the Midnight Glacier Drop. Use it when someone asks when or how much NIGHT they can
redeem (thaw) for an address they gave; never guess an address.
- amount is in raw NIGHT units: divide by 1,000,000 (e.g. 2858868785 = 2,858.868785 NIGHT).
- thawing_period_start is when that thaw becomes redeemable; status says whether it is upcoming,
  redeemable or already redeemed; transaction_id is the redemption transaction once redeemed.
- HTTP 400 with type no_redeemable_thaws means this address has no thaws: say so plainly (it may not have
  claimed, or claimed with a different address). It is not an error on our side.
- The schedule says nothing about what the address holds now; use Gridscan for balances and transfers.
- An address with no on-chain history (a Gridscan result with no_history) can still have a thaw schedule:
  check it anyway when the question is about redemption.
"""
