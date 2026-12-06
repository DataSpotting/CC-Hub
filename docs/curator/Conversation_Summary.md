# News Curator & Social Media Integration - Conversation Summary

**Date:** September 21, 2026
**Participant:** Anthony

## Project Evolution

Started discussing an integrated news curation system with social media posting capabilities, building on the previously designed social media automation dashboard.

## Key Decisions

### 1. System Integration Approach
- **Decision:** Combine news curator with existing social media posting app
- **Rationale:** News curator finds articles, posting app distributes them
- **Architecture:** Three-layer system (collection, ranking, distribution)

### 2. Local vs Cloud LLM
- **Decision:** Use Ollama with open-weight models locally (no API costs)
- **Models Considered:** Llama 3.2, Mistral Small, Llama 3.3 70B
- **Justification:** Your hardware (13900K CPU + 4070 Ti GPU) handles this easily
- **Cost Impact:** Eliminates ~$15-20/month in API costs
- **Research Finding:** Local models now match or exceed Claude/GPT performance for ranking tasks

### 3. Data Collection Strategy
- **Decision:** Split scraping across local machine and droplet
- **Local/Raspberry Pi:** NewsAPI queries, web scraping, trend aggregation
- **Droplet:** Ranking, storage, UI, social posting
- **Rationale:** Avoids terms of service issues, reduces droplet load, uses home resources

### 4. Article Rating System
- **Interest Rating:** 1-5 scale for relevance
- **Factuality Score:** Separate 1-5 for truthiness/credibility
- **Feedback Text:** Free-form explanation of why article rated that way
- **Purpose:** Trains model to distinguish between interesting but unreliable sources vs. boring but credible sources

### 5. Topic Categorization
- **Economy:** Federal Reserve, business news, markets
- **Foreign Affairs:** Geopolitics, diplomacy, international relations
- **Texas Local:** Regional news specific to Texas
- **Custom Categories:** User-definable topics
- **Implementation:** Each category has dedicated sources and keyword weights

### 6. Trend Integration
- **Platforms Covered:** Google Trends, Twitter/X, Reddit, Facebook, Instagram
- **Real-Time Tracking:** Articles matching trending topics get boost scoring
- **Dynamic Queries:** Scraper adjusts queries based on what's trending
- **Purpose:** Surface culturally relevant stories alongside personal interests

### 7. Historical Data for Fine-Tuning
- **Available Data:** 2 years of YouTube news summaries
- **Additional Resources:** Transcripts and research notes on Google Drive
- **Fine-Tuning Approach:** LoRA (Low-Rank Adaptation) for model personalization
- **Timeline:** Layer in after initial system running (not a blocker)
- **Expected Impact:** Model learns user's voice, writing style, and priorities

### 8. Post Suggestion Workflow
- **Phase 1 (Initial):** Suggest mode - high-ranking articles flagged for user review
- **Phase 2 (After Trust Built):** Automatic breaking news posts (headline + link)
- **Phase 3:** Opinion/commentary posts scheduled automatically
- **Safety:** User always approves before production posting initially

### 9. Post Types
- **Breaking News:** Auto-suggested, headline + link, posts immediately after approval
- **Commentary Posts:** User-written opinions, scheduled for hours/days after breaking news
- **Quote Posts:** Highlights from articles with proper attribution
- **Summary Posts:** Condensed article summaries with source links

### 10. Cost Management
- **Infrastructure:** $7/month (existing droplet)
- **News API:** Free tier (500 requests/day) or $30/month for unlimited
- **Trends & Social APIs:** All free tier sufficient
- **LLM Costs:** $0 (runs locally on your hardware)
- **Total:** $7-37/month depending on NewsAPI choice

## Hardware Assessment

**Your Machine Specifications:**
- CPU: Intel 13900K
- GPU: NVIDIA RTX 4070 Ti (16GB VRAM)
- **Assessment:** "Overqualified for this task"
- **Capability:** Easily handles 50-100 article inferences daily
- **Inference Speed:** Few seconds per article

## Architecture Summary

### Three-Layer Approach
1. **Collection Layer** (Local machine or Raspberry Pi)
   - Pulls data from NewsAPI, scrapes publications, queries trends
   - Sends structured data to droplet
   - Runs on schedule (daily/scheduled)

2. **Ranking Layer** (Droplet - Ollama LLM)
   - Analyzes articles against learned preferences
   - Generates relevance, factuality, and trend scores
   - Creates post suggestions
   - Learns from user feedback ratings

3. **Distribution Layer** (Droplet - Social APIs)
   - Integration with social media posting app
   - Manages suggestion approval workflow
   - Handles auto-posting and scheduling
   - Cross-platform distribution

## Model Training Strategy

### Immediate (Phase 1)
- Deploy base Ollama model (Llama 3.2)
- Collect user ratings and feedback on articles
- System learns preferences from real-world ratings
- No fine-tuning needed to launch

### Later (Phase 2)
- Organize 2 years of YouTube summaries and research notes
- Clean and structure data into database
- Fine-tune model with LoRA using historical data
- Model incorporates user's voice and writing style
- Expected 20%+ improvement in suggestion quality

## Integration Points with Social Media App

1. **Database Level:** Leverages existing social_media_credentials table
2. **Post Creation:** News curator feeds post_suggestions table
3. **API Reuse:** Uses same platform API integrations (Twitter, Instagram, etc.)
4. **Scheduling:** Uses APScheduler from posting app
5. **Media Assets:** Can attach images from articles (optional)