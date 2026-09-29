# News Curator & Social Media Integration - Project Parameters

## Project Overview

Build an integrated system that curates personalized news articles from multiple sources and platforms, ranks them based on learned preferences and real-time trends, and automatically suggests or posts summaries to social media platforms. The system combines intelligent news aggregation with the previously designed social media automation dashboard.

## Tech Stack

**Backend:** FastAPI (Python)
**Frontend:** HTML, CSS, JavaScript
**Database:** MySQL (existing on DigitalOcean droplet)
**Local LLM:** Ollama with Llama 3.2 or Mistral Small
**Task Scheduler:** APScheduler
**Data Sources:** NewsAPI, Google Trends API, Twitter API, Reddit API, web scrapers (Beautiful Soup, Selenium)
**Machine Learning:** LoRA fine-tuning for Ollama models
**Hosting:** DigitalOcean droplet + local machine/Raspberry Pi for scraping

## System Architecture

### Three-Layer System

1. **Data Collection Layer** (Local Machine or Raspberry Pi)
   - NewsAPI queries for structured news
   - Web scrapers for paid publications
   - Trend aggregation from social platforms
   - Runs periodically (daily or scheduled)
   - Sends data to droplet database

2. **Ranking & Curation Layer** (DigitalOcean Droplet)
   - Ollama local LLM for article analysis
   - Relevance scoring based on learned preferences
   - Trend integration and weighting
   - Category-specific ranking
   - Post suggestion generation

3. **Distribution Layer** (Droplet + Social APIs)
   - Integration with social media posting app
   - Suggestion approval workflow
   - Auto-post scheduling for breaking news
   - Opinion post scheduling
   - Cross-platform distribution

## Core Features

### 1. Multi-Source News Aggregation
- NewsAPI for structured news feeds
- Web scraping for paid publications (NYT, WSJ, etc.)
- Reddit trending topics and subreddits
- Custom RSS feeds
- Social media trend tracking
- Local news sources (configurable by region)

### 2. Intelligent Article Ranking
- Local Ollama LLM analysis (no API costs)
- User preference learning via 1-5 rating system
- Free text feedback explaining ratings
- Factuality/truthiness scoring (separate from interest)
- Topic categorization (Economy, Foreign Affairs, Local, etc.)
- Trend boost scoring (articles matching trending topics)

### 3. Category-Specific Feeds
- **Economy:** Federal Reserve, business news, market data
- **Foreign Affairs:** Geopolitics, international relations, diplomatic news
- **Local (Texas):** Regional news, state-specific coverage
- **Custom Categories:** User-definable topic areas
- Each category has dedicated sources and keyword weights

### 4. Trend Integration
- Google Trends API queries
- Twitter trending topics
- Reddit trending subreddits
- Facebook trending topics
- Instagram trending hashtags
- Dynamic query adjustment based on trends

### 5. Post Suggestion Workflow
- High-ranking articles trigger post suggestions
- Suggested posts appear in dashboard
- User reviews article summary
- User approves or rejects suggestion
- Approved posts feed into social media posting app
- Rejection feedback trains the model

### 6. Automated Post Types
- **Breaking News:** Headline + link, auto-posts immediately (after setup)
- **Commentary Posts:** User-authored opinions scheduled for later
- **Quote Posts:** From article highlights with attribution
- **Summary Posts:** Condensed article summaries with source

### 7. Fine-Tuning with Historical Data
- Two years of YouTube news summaries as training data
- Research notes and transcripts from Google Drive
- Fine-tuning with LoRA for personalization
- Model learns user's voice and priorities
- Progressive improvement as feedback accumulates

## Cost Analysis

**Hosting:** $7/month (existing droplet)
**NewsAPI:** Free tier (500 requests/day) or $30/month paid tier
**Google Trends API:** Free
**Twitter API:** Free tier or paid (depends on usage)
**Reddit API:** Free
**Web Scraping:** Free (local resources)
**Local LLM:** Free (runs on your hardware)
**Fine-Tuning:** Free (runs on your hardware)

**Total Monthly Cost:** $7-37/month (just hosting + optional NewsAPI upgrade)