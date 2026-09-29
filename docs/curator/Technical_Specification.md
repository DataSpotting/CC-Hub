# News Curator & Social Media Integration - Technical Specification

## System Overview

An intelligent news curation system that aggregates articles from multiple sources, analyzes them using a local LLM (Ollama), scores them based on learned preferences and real-time trends, and automatically suggests or posts summaries to social media platforms. Integrates seamlessly with the social media posting application through a shared MySQL database on DigitalOcean.

---

## PART A: SYSTEM ARCHITECTURE

### A1. Three-Layer Architecture

```
┌─────────────────────────────────────────────────────────┐
│         Layer 1: Data Collection                        │
│                                                         │
│  ┌──────────────────────────────────────────────────┐  │
│  │  Local Machine or Raspberry Pi                   │  │
│  │  - NewsAPI queries                               │  │
│  │  - Web scrapers (Beautiful Soup, Selenium)       │  │
│  │  - Trend aggregators (Google, Twitter, Reddit)   │  │
│  │  - Scheduled daily collection (6-8 AM)           │  │
│  │  - Sends structured data to droplet              │  │
│  └──────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────┘
         │ HTTP POST with article data
         ↓
┌─────────────────────────────────────────────────────────┐
│         Layer 2: Ranking & Analysis                     │
│                                                         │
│  ┌──────────────────────────────────────────────────┐  │
│  │  DigitalOcean Droplet                            │  │
│  │  - Ollama LLM (Llama 3.2 / Mistral Small)        │  │
│  │  - Article ranking and scoring                   │  │
│  │  - Relevance analysis                            │  │
│  │  - Trend integration                             │  │
│  │  - Post suggestion generation                    │  │
│  │  - Model learning from feedback                  │  │
│  │  - LoRA fine-tuning (background task)            │  │
│  └──────────────────────────────────────────────────┘  │
│  ┌──────────────────────────────────────────────────┐  │
│  │  MySQL Database                                  │  │
│  │  - articles, article_ratings                     │  │
│  │  - sources, topics, trends                       │  │
│  │  - post_suggestions                              │  │
│  │  - model_versions, training_data                 │  │
│  └──────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────┘
         │ Approved suggestions
         ↓
┌─────────────────────────────────────────────────────────┐
│         Layer 3: Distribution                           │
│                                                         │
│  ┌──────────────────────────────────────────────────┐  │
│  │  Social Media Posting App                        │  │
│  │  - Suggestion approval workflow                  │  │
│  │  - Auto-post of breaking news                    │  │
│  │  - Opinion post scheduling                       │  │
│  │  - Cross-platform distribution                   │  │
│  │  - Shares API credentials with news curator      │  │
│  └──────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────┘
         │ API Calls to platforms
         ↓
         Social Media Platforms
```

### A2. Data Flow Pipeline

```
6:00 AM: NewsAPI collection → POST /api/articles/ingest
7:00 AM: Web scraper batch → POST /api/articles/ingest
8:00 AM: Trend aggregation → POST /api/trends/update

Throughout day:
  - Articles queue in database
  - Ollama analyzes each article
  - Scores: relevance (40%), factuality (40%), trend (20%)
  - Combined score = relevance + factuality + trend_boost
  - Score > 65 → Generate post suggestion
  - Suggestion appears in user dashboard

User action:
  - Reviews suggested article
  - Approves or rejects suggestion
  - Approved → Entry in social_media_posting.scheduled_posts
  - Social posting app detects and posts
  - Rejection feedback trains model

Optional - LoRA Fine-tuning (weekly):
  - Gather recent ratings/feedback
  - Prepare training data from YouTube summaries + research notes
  - Fine-tune model weights with LoRA
  - Test new version before promotion to production
```

---

## PART B: DATABASE SCHEMA (ADDITIONS TO EXISTING DB)

### B1. Articles Table

```sql
CREATE TABLE articles (
    id INT PRIMARY KEY AUTO_INCREMENT,
    title VARCHAR(500) NOT NULL,
    url VARCHAR(1000) UNIQUE NOT NULL,
    source_id INT NOT NULL,
    content LONGTEXT,
    summary TEXT,
    published_date DATETIME,
    fetched_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    category VARCHAR(50),
    content_hash VARCHAR(64),
    is_duplicate BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (source_id) REFERENCES sources(id),
    INDEX (published_date),
    INDEX (source_id),
    INDEX (category),
    INDEX (created_at),
    FULLTEXT INDEX (title, content),
    UNIQUE KEY (url)
);
```

**Purpose:** Store raw article data fetched from sources
**Key Fields:**
- `content_hash`: Detect duplicate articles from different sources
- `summary`: Generated by LLM or scraped metadata
- `category`: Assigned by collector or source configuration

### B2. Sources Table

```sql
CREATE TABLE sources (
    id INT PRIMARY KEY AUTO_INCREMENT,
    name VARCHAR(255) UNIQUE NOT NULL,
    url VARCHAR(500),
    source_type ENUM('api', 'rss', 'scraper', 'reddit', 'twitter', 'manual') DEFAULT 'api',
    credibility_score FLOAT DEFAULT 0.5,
    priority_weight FLOAT DEFAULT 1.0,
    last_checked DATETIME,
    is_active BOOLEAN DEFAULT TRUE,
    scraper_config JSON,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX (source_type),
    INDEX (is_active),
    INDEX (credibility_score)
);
```

**Purpose:** Manage article sources and their characteristics
**Examples:**
- NewsAPI (api, credibility 0.9)
- Wall Street Journal (scraper, credibility 0.95)
- Town Hall (scraper, credibility 0.4)
- Reddit /r/news (scraper, credibility 0.6)
- Twitter trending (api, credibility 0.5)

### B3. Article Ratings Table

```sql
CREATE TABLE article_ratings (
    id INT PRIMARY KEY AUTO_INCREMENT,
    article_id INT NOT NULL,
    user_id INT,
    interest_rating INT CHECK (interest_rating >= 1 AND interest_rating <= 5),
    factuality_score INT CHECK (factuality_score >= 1 AND factuality_score <= 5),
    feedback_text TEXT,
    model_version VARCHAR(50),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (article_id) REFERENCES articles(id),
    INDEX (article_id),
    INDEX (created_at),
    INDEX (model_version)
);
```

**Purpose:** Collect user feedback to train model
**Key Fields:**
- `interest_rating`: How relevant/interesting (1=boring, 5=must read)
- `factuality_score`: How trustworthy (1=fake news, 5=verified fact)
- `feedback_text`: Explanation of ratings (feeds into fine-tuning)
- `model_version`: Track which model version generated the suggestion

### B4. Article Scores Table

```sql
CREATE TABLE article_scores (
    id INT PRIMARY KEY AUTO_INCREMENT,
    article_id INT NOT NULL UNIQUE,
    relevance_score FLOAT,
    factuality_score FLOAT,
    trend_boost FLOAT DEFAULT 0.0,
    combined_score FLOAT,
    reasoning TEXT,
    trending_match VARCHAR(255),
    model_version VARCHAR(50),
    calculated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (article_id) REFERENCES articles(id),
    INDEX (article_id),
    INDEX (combined_score DESC),
    INDEX (calculated_at)
);
```

**Purpose:** Store LLM analysis results
**Calculation:**
```
combined_score = (relevance_score * 0.40) + 
                 (factuality_score * 0.40) + 
                 (trend_boost * 0.20)
```

### B5. Topics Table

```sql
CREATE TABLE topics (
    id INT PRIMARY KEY AUTO_INCREMENT,
    name VARCHAR(255) UNIQUE NOT NULL,
    category VARCHAR(100),
    description TEXT,
    keywords JSON,
    source_ids JSON,
    weight FLOAT DEFAULT 1.0,
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX (category),
    INDEX (is_active)
);
```

**Example Data:**
```sql
INSERT INTO topics (name, category, keywords, source_ids, weight) VALUES
('Federal Reserve Policy', 'Economy', '["fed", "interest rates", "jerome powell", "monetary policy"]', '[1, 5, 8]', 2.0),
('Geopolitics', 'Foreign Affairs', '["china", "russia", "nato", "ukraine"]', '[2, 3, 6]', 1.5),
('Texas News', 'Local', '["texas", "austin", "dallas", "houston"]', '[10, 11, 12]', 1.0);
```

### B6. Trends Table

```sql
CREATE TABLE trends (
    id INT PRIMARY KEY AUTO_INCREMENT,
    platform VARCHAR(50),
    trend_name VARCHAR(500),
    trend_rank INT,
    trend_volume INT,
    detected_date DATETIME DEFAULT CURRENT_TIMESTAMP,
    articles_matching INT DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX (platform),
    INDEX (trend_name),
    INDEX (detected_date),
    INDEX (trend_volume DESC)
);
```

**Purpose:** Track trending topics to boost relevant articles
**Sources:** Google Trends, Twitter, Reddit, Facebook, Instagram

### B7. Post Suggestions Table

```sql
CREATE TABLE post_suggestions (
    id INT PRIMARY KEY AUTO_INCREMENT,
    article_id INT NOT NULL,
    suggested_headline VARCHAR(500),
    suggested_body LONGTEXT,
    platforms JSON,
    model_version VARCHAR(50),
    user_approved BOOLEAN,
    rejection_reason TEXT,
    posted_at DATETIME,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (article_id) REFERENCES articles(id),
    INDEX (article_id),
    INDEX (user_approved),
    INDEX (created_at)
);
```

**Purpose:** Suggested posts awaiting user approval
**Integration:** When approved, creates entry in social_media_posting.scheduled_posts

### B8. Training Data Table

```sql
CREATE TABLE training_data (
    id INT PRIMARY KEY AUTO_INCREMENT,
    source_type ENUM('youtube_summary', 'research_notes', 'article_feedback', 'manual') DEFAULT 'manual',
    content LONGTEXT NOT NULL,
    category VARCHAR(100),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    used_in_training BOOLEAN DEFAULT FALSE,
    training_version VARCHAR(50),
    INDEX (source_type),
    INDEX (used_in_training)
);
```

**Purpose:** Store historical data for model fine-tuning
**Sources:**
- YouTube transcripts (converted to text)
- Research notes from Google Drive
- User feedback from article_ratings
- Manual entries

### B9. Model Versions Table

```sql
CREATE TABLE model_versions (
    id INT PRIMARY KEY AUTO_INCREMENT,
    model_name VARCHAR(100),
    base_model VARCHAR(100),
    lora_weights_path VARCHAR(500),
    is_production BOOLEAN DEFAULT FALSE,
    accuracy_score FLOAT,
    training_date DATETIME,
    training_examples INT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX (is_production),
    INDEX (accuracy_score)
);
```

**Purpose:** Track fine-tuned model versions
**Example:**
```sql
INSERT INTO model_versions 
(model_name, base_model, lora_weights_path, is_production, training_examples)
VALUES
('curator-v1-base', 'Llama 3.2', NULL, TRUE, 0),
('curator-v1-finetuned', 'Llama 3.2', '/models/lora_weights_v1.pth', FALSE, 2000);
```

---

## PART C: DATA COLLECTION LAYER

### C1. NewsAPI Collector

```python
import requests
from datetime import datetime, timedelta
import hashlib

class NewsAPICollector:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://newsapi.org/v2"
    
    async def collect_news(self, queries: List[str] = None, days_back: int = 1):
        """Fetch news articles from NewsAPI"""
        
        if queries is None:
            # Default queries based on topics
            queries = [
                'Federal Reserve monetary policy',
                'international relations diplomacy',
                'Texas news',
            ]
        
        articles_collected = []
        
        for query in queries:
            try:
                # Fetch from past N days
                from_date = (datetime.now() - timedelta(days=days_back)).isoformat()
                
                response = requests.get(
                    f"{self.base_url}/everything",
                    params={
                        'q': query,
                        'from': from_date,
                        'sortBy': 'publishedAt',
                        'language': 'en',
                        'apiKey': self.api_key,
                        'pageSize': 100
                    }
                )
                
                if response.status_code != 200:
                    print(f"NewsAPI error for '{query}': {response.status_code}")
                    continue
                
                data = response.json()
                
                for article in data.get('articles', []):
                    # Generate content hash to detect duplicates
                    content_hash = hashlib.sha256(
                        (article['title'] + article['url']).encode()
                    ).hexdigest()
                    
                    articles_collected.append({
                        'title': article['title'],
                        'url': article['url'],
                        'source': article['source']['name'],
                        'content': article.get('content', ''),
                        'summary': article.get('description', ''),
                        'published_date': article['publishedAt'],
                        'content_hash': content_hash,
                        'category': query.split()[0]
                    })
            
            except Exception as e:
                print(f"Error collecting from NewsAPI: {e}")
        
        # Insert into database
        await self.store_articles(articles_collected)
        return articles_collected
    
    async def store_articles(self, articles: List[dict]):
        """Store articles in database"""
        
        for article in articles:
            # Get or create source
            source = db.query(Source).filter(
                Source.name == article['source']
            ).first()
            
            if not source:
                source = Source(
                    name=article['source'],
                    source_type='api',
                    credibility_score=0.8
                )
                db.add(source)
                db.commit()
            
            # Check for duplicate
            existing = db.query(Article).filter(
                Article.content_hash == article['content_hash']
            ).first()
            
            if existing:
                existing.is_duplicate = True
                db.commit()
                continue
            
            # Store article
            db_article = Article(
                title=article['title'],
                url=article['url'],
                source_id=source.id,
                content=article['content'],
                summary=article['summary'],
                published_date=article['published_date'],
                category=article['category'],
                content_hash=article['content_hash']
            )
            db.add(db_article)
        
        db.commit()
```

### C2. Web Scraper

```python
from bs4 import BeautifulSoup
import requests
from selenium import webdriver
from selenium.webdriver.common.by import By

class WebScraper:
    def __init__(self):
        self.session = requests.Session()
    
    async def scrape_nyt(self):
        """Scrape New York Times (paid publications)"""
        
        # Note: This requires authorized access or web scraping compliant method
        # For demo, using RSS feed or public endpoints
        
        try:
            response = self.session.get('https://feeds.nytimes.com/services/xml/rss/nyt/World.xml')
            from xml.etree import ElementTree as ET
            
            root = ET.fromstring(response.content)
            articles = []
            
            for item in root.findall('.//item'):
                title = item.find('title')
                link = item.find('link')
                description = item.find('description')
                pubDate = item.find('pubDate')
                
                articles.append({
                    'title': title.text if title is not None else '',
                    'url': link.text if link is not None else '',
                    'summary': description.text if description is not None else '',
                    'published_date': pubDate.text if pubDate is not None else '',
                    'source': 'New York Times',
                    'category': 'World'
                })
            
            return articles
        
        except Exception as e:
            print(f"Error scraping NYT: {e}")
            return []
    
    async def scrape_reddit(self):
        """Scrape Reddit trending topics"""
        
        try:
            response = self.session.get(
                'https://www.reddit.com/r/news/top.json?t=day',
                headers={'User-Agent': 'Mozilla/5.0'}
            )
            
            data = response.json()
            articles = []
            
            for post in data['data']['children']:
                post_data = post['data']
                
                articles.append({
                    'title': post_data['title'],
                    'url': post_data['url'],
                    'summary': post_data['selftext'][:500],
                    'published_date': datetime.fromtimestamp(post_data['created_utc']),
                    'source': 'Reddit',
                    'category': 'News',
                    'engagement_score': post_data['score']
                })
            
            return articles
        
        except Exception as e:
            print(f"Error scraping Reddit: {e}")
            return []
```

### C3. Trend Aggregator

```python
import requests
from datetime import datetime

class TrendAggregator:
    def __init__(self):
        self.session = requests.Session()
    
    async def get_google_trends(self):
        """Fetch Google Trends"""
        
        # Using pytrends library
        from pytrends.request import TrendReq
        
        try:
            pytrends = TrendReq(hl='en-US', tz=360)
            trending_searches = pytrends.trending_searches(pn='united_states')
            
            trends = []
            for i, trend in enumerate(trending_searches.values):
                trends.append({
                    'platform': 'google',
                    'trend_name': trend,
                    'trend_rank': i + 1,
                    'trend_volume': 100 - (i * 2)  # Estimated volume
                })
            
            return trends
        
        except Exception as e:
            print(f"Error getting Google Trends: {e}")
            return []
    
    async def get_twitter_trends(self, api_key: str):
        """Fetch Twitter/X trending topics"""
        
        try:
            import tweepy
            
            client = tweepy.Client(bearer_token=api_key)
            
            # WOEID 1 = worldwide
            trends = client.get_place_trends(id=1)
            
            trend_list = []
            for i, trend in enumerate(trends['trends'][:30]):
                trend_list.append({
                    'platform': 'twitter',
                    'trend_name': trend['name'],
                    'trend_rank': i + 1,
                    'trend_volume': trend.get('tweet_volume', 0)
                })
            
            return trend_list
        
        except Exception as e:
            print(f"Error getting Twitter trends: {e}")
            return []
    
    async def store_trends(self, trends: List[dict]):
        """Store trends in database"""
        
        for trend in trends:
            db_trend = Trend(
                platform=trend['platform'],
                trend_name=trend['trend_name'],
                trend_rank=trend['trend_rank'],
                trend_volume=trend.get('trend_volume', 0)
            )
            db.add(db_trend)
        
        db.commit()
```

### C4. Scheduled Collection Job

```python
from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime

class CollectionScheduler:
    def __init__(self):
        self.scheduler = BackgroundScheduler()
    
    def start(self):
        """Start scheduled collection jobs"""
        
        # 6 AM: NewsAPI collection
        self.scheduler.add_job(
            self.run_newsapi,
            'cron',
            hour=6,
            minute=0,
            id='newsapi_collection'
        )
        
        # 7 AM: Web scraper batch
        self.scheduler.add_job(
            self.run_web_scraper,
            'cron',
            hour=7,
            minute=0,
            id='web_scraper'
        )
        
        # 8 AM: Trend aggregation
        self.scheduler.add_job(
            self.run_trends,
            'cron',
            hour=8,
            minute=0,
            id='trend_aggregation'
        )
        
        self.scheduler.start()
    
    async def run_newsapi(self):
        """Execute NewsAPI collection"""
        collector = NewsAPICollector(api_key=os.getenv('NEWSAPI_KEY'))
        await collector.collect_news()
    
    async def run_web_scraper(self):
        """Execute web scrapers"""
        scraper = WebScraper()
        nyt_articles = await scraper.scrape_nyt()
        reddit_articles = await scraper.scrape_reddit()
        # Store both...
    
    async def run_trends(self):
        """Execute trend aggregation"""
        aggregator = TrendAggregator()
        google_trends = await aggregator.get_google_trends()
        twitter_trends = await aggregator.get_twitter_trends(
            api_key=os.getenv('TWITTER_API_KEY')
        )
        await aggregator.store_trends(google_trends + twitter_trends)
```

---

## PART D: OLLAMA LLM INTEGRATION

### D1. Article Ranking with Ollama

```python
import requests
import json

class OllamaRanker:
    def __init__(self, model_name: str = "llama2", ollama_url: str = "http://localhost:11434"):
        self.model_name = model_name
        self.ollama_url = ollama_url
    
    async def rank_article(self, article: dict, topics: List[dict], trends: List[dict]) -> dict:
        """Rank single article using Ollama"""
        
        # Build context prompt
        topics_text = ", ".join([t['name'] for t in topics])
        trending_text = ", ".join([t['trend_name'] for t in trends[:10]])
        
        prompt = f"""
You are an expert news curator analyzing article relevance for a reader with specific interests.

Reader Interests: {topics_text}

Current Trending Topics: {trending_text}

Analyze this article:
Title: {article['title']}
Source: {article.get('source', 'Unknown')}
Summary: {article.get('summary', '')}
Published: {article.get('published_date', '')}

Provide JSON response with ONLY this structure (no markdown, no extra text):
{{
    "relevance_score": (1-5 scale, how relevant to reader interests),
    "factuality_score": (1-5 scale, how trustworthy the source),
    "reasoning": (brief explanation),
    "trending_match": (yes/no - does this match trending topics)
}}
"""
        
        try:
            response = requests.post(
                f"{self.ollama_url}/api/generate",
                json={
                    "model": self.model_name,
                    "prompt": prompt,
                    "stream": False
                }
            )
            
            if response.status_code != 200:
                raise Exception(f"Ollama error: {response.status_code}")
            
            # Parse response
            result = response.json()
            response_text = result['response'].strip()
            
            # Extract JSON
            import json
            scores = json.loads(response_text)
            
            return {
                'article_id': article['id'],
                'relevance_score': scores['relevance_score'],
                'factuality_score': scores['factuality_score'],
                'reasoning': scores['reasoning'],
                'trending_match': scores['trending_match'],
                'model_version': self.model_name
            }
        
        except Exception as e:
            print(f"Error ranking article: {e}")
            return None
    
    async def rank_all_new_articles(self):
        """Rank all unscored articles"""
        
        # Get topics and trends
        topics = db.query(Topic).filter(Topic.is_active == True).all()
        trends = db.query(Trend).filter(
            Trend.detected_date >= datetime.now() - timedelta(days=1)
        ).all()
        
        # Get unscored articles
        unscored = db.query(Article).filter(
            ~Article.scores.any()
        ).all()
        
        for article in unscored:
            scores = await self.rank_article(
                article.__dict__,
                [t.__dict__ for t in topics],
                [tr.__dict__ for tr in trends]
            )
            
            if scores:
                # Calculate combined score
                combined = (scores['relevance_score'] * 0.40 + 
                           scores['factuality_score'] * 0.40)
                
                # Add trend boost
                if scores['trending_match'] == 'yes':
                    combined += 0.20
                
                combined_score = combined * 10  # Scale to 0-10
                
                # Store scores
                score_record = ArticleScore(
                    article_id=article.id,
                    relevance_score=scores['relevance_score'],
                    factuality_score=scores['factuality_score'],
                    trend_boost=0.20 if scores['trending_match'] == 'yes' else 0.0,
                    combined_score=combined_score,
                    reasoning=scores['reasoning'],
                    trending_match=scores['trending_match'],
                    model_version=self.model_name
                )
                db.add(score_record)
        
        db.commit()
```

### D2. Post Suggestion Generation

```python
class PostSuggestionGenerator:
    def __init__(self, model_name: str = "llama2", ollama_url: str = "http://localhost:11434"):
        self.model_name = model_name
        self.ollama_url = ollama_url
    
    async def generate_suggestion(self, article: dict, scores: dict) -> dict:
        """Generate social media post suggestion for article"""
        
        prompt = f"""
Generate a concise social media post suggesting this news article.

Article: {article['title']}
Source: {article.get('source')}
Summary: {article.get('summary')}

Create JSON with ONLY this structure:
{{
    "headline": (catchy 280-char headline for Twitter),
    "body": (2-3 sentence summary for longer posts),
    "suggested_platforms": (list of best platforms: twitter, instagram, threads, facebook, reddit),
    "hashtags": (relevant hashtags)
}}
"""
        
        try:
            response = requests.post(
                f"{self.ollama_url}/api/generate",
                json={
                    "model": self.model_name,
                    "prompt": prompt,
                    "stream": False
                }
            )
            
            result = response.json()
            suggestion = json.loads(result['response'].strip())
            
            return suggestion
        
        except Exception as e:
            print(f"Error generating suggestion: {e}")
            return None
    
    async def create_suggestions_for_high_scoring(self):
        """Create suggestions for articles scoring > 65"""
        
        high_scoring = db.query(Article).join(
            ArticleScore
        ).filter(
            ArticleScore.combined_score > 65,
            ~Article.suggestions.any()
        ).all()
        
        for article in high_scoring:
            scores = db.query(ArticleScore).filter(
                ArticleScore.article_id == article.id
            ).first()
            
            suggestion = await self.generate_suggestion(
                article.__dict__,
                scores.__dict__
            )
            
            if suggestion:
                suggestion_record = PostSuggestion(
                    article_id=article.id,
                    suggested_headline=suggestion['headline'],
                    suggested_body=suggestion['body'],
                    platforms=json.dumps(suggestion['suggested_platforms']),
                    model_version=self.model_name,
                    user_approved=False
                )
                db.add(suggestion_record)
        
        db.commit()
```

---

## PART E: MODEL FINE-TUNING WITH LORA

### E1. Training Data Preparation

```python
import json
from pathlib import Path

class TrainingDataPrep:
    def __init__(self):
        pass
    
    async def import_youtube_transcripts(self, drive_folder_id: str):
        """Import YouTube news summaries from Google Drive"""
        
        # Use Google Drive API to fetch transcript files
        # Convert transcripts to structured training format
        
        training_examples = []
        
        # Example structure of training data
        for transcript in transcripts:
            example = {
                "input": transcript['content'][:500],  # First 500 chars
                "output": transcript['summary'],
                "category": transcript.get('category', 'news'),
                "quality_rating": 4.5  # Based on historical performance
            }
            training_examples.append(example)
        
        return training_examples
    
    async def import_research_notes(self, drive_folder_id: str):
        """Import research notes and articles from Google Drive"""
        
        research_data = []
        
        # Fetch files from Drive and convert to training format
        for file in files:
            example = {
                "input": file['content'],
                "output": file['summary_or_analysis'],
                "source": file['filename'],
                "quality_rating": 4.0
            }
            research_data.append(example)
        
        return research_data
    
    async def import_article_feedback(self):
        """Use article ratings as training data"""
        
        feedback_data = []
        
        # Query articles with high-quality ratings
        rated_articles = db.query(Article).join(
            ArticleRating
        ).filter(
            ArticleRating.interest_rating >= 4,
            ArticleRating.factuality_score >= 4,
            ArticleRating.feedback_text != None
        ).all()
        
        for article in rated_articles:
            rating = db.query(ArticleRating).filter(
                ArticleRating.article_id == article.id
            ).first()
            
            example = {
                "input": article.summary[:500],
                "output": rating.feedback_text,
                "relevance": rating.interest_rating,
                "factuality": rating.factuality_score,
                "source": "user_feedback"
            }
            feedback_data.append(example)
        
        return feedback_data
    
    async def prepare_training_dataset(self):
        """Combine all training data sources"""
        
        youtube_data = await self.import_youtube_transcripts(drive_folder_id)
        research_data = await self.import_research_notes(drive_folder_id)
        feedback_data = await self.import_article_feedback()
        
        all_data = youtube_data + research_data + feedback_data
        
        # Save to file for LoRA training
        with open('/training/training_data.jsonl', 'w') as f:
            for example in all_data:
                f.write(json.dumps(example) + '\n')
        
        # Store in database
        for example in all_data:
            training_record = TrainingData(
                source_type='mixed',
                content=json.dumps(example),
                category=example.get('category', 'general'),
                used_in_training=False
            )
            db.add(training_record)
        
        db.commit()
        
        return len(all_data)
```

### E2. LoRA Fine-Tuning

```python
from peft import LoraConfig, get_peft_model
import subprocess
import json

class LoRAFineTuner:
    def __init__(self, base_model: str = "meta-llama/Llama-2-7b"):
        self.base_model = base_model
        self.output_dir = '/models/lora_weights'
    
    async def configure_lora(self):
        """Configure LoRA parameters"""
        
        lora_config = LoraConfig(
            r=8,  # LoRA rank
            lora_alpha=32,  # LoRA scaling
            target_modules=["q_proj", "v_proj"],
            lora_dropout=0.05,
            bias="none",
            task_type="CAUSAL_LM"
        )
        
        return lora_config
    
    async def fine_tune(self, training_data_file: str, num_epochs: int = 3):
        """Fine-tune model with LoRA"""
        
        # Using Ollama's fine-tuning interface
        # Or using Hugging Face trainer with LoRA
        
        try:
            # Prepare training script
            train_script = f"""
import json
from peft import LoraConfig, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer, Trainer, TrainingArguments

# Load base model
model = AutoModelForCausalLM.from_pretrained("{self.base_model}")
tokenizer = AutoTokenizer.from_pretrained("{self.base_model}")

# Configure LoRA
lora_config = LoraConfig(
    r=8,
    lora_alpha=32,
    target_modules=["q_proj", "v_proj"],
    lora_dropout=0.05,
    bias="none"
)

model = get_peft_model(model, lora_config)

# Training args
training_args = TrainingArguments(
    output_dir="{self.output_dir}",
    num_train_epochs={num_epochs},
    per_device_train_batch_size=4,
    learning_rate=2e-4,
    logging_steps=100,
    save_steps=500
)

# Load training data
with open("{training_data_file}") as f:
    training_data = [json.loads(line) for line in f]

# Train
trainer = Trainer(
    model=model,
    args=training_args,
    train_dataset=training_data
)

trainer.train()
model.save_pretrained("{self.output_dir}/final")
"""
            
            # Write and execute training script
            with open('/training/train.py', 'w') as f:
                f.write(train_script)
            
            result = subprocess.run(
                ['python', '/training/train.py'],
                capture_output=True,
                text=True
            )
            
            if result.returncode != 0:
                raise Exception(f"Training failed: {result.stderr}")
            
            # Record model version
            model_version = ModelVersion(
                model_name='curator-finetuned',
                base_model=self.base_model,
                lora_weights_path=f"{self.output_dir}/final",
                is_production=False,
                training_examples=len(training_data),
                training_date=datetime.now()
            )
            db.add(model_version)
            db.commit()
            
            return model_version.id
        
        except Exception as e:
            print(f"Fine-tuning error: {e}")
            raise
    
    async def evaluate_model(self, model_version_id: int) -> float:
        """Test model on validation set"""
        
        # Compare new model against baseline on recent articles
        # with user ratings
        
        model_version = db.query(ModelVersion).filter(
            ModelVersion.id == model_version_id
        ).first()
        
        # Load new model with LoRA weights
        # Test on recent high-quality rated articles
        # Calculate accuracy/F1 score
        # Store in model_version.accuracy_score
        
        pass
```

---

## PART F: FASTAPI INTEGRATION ENDPOINTS

### F1. Article Management Endpoints

```python
from fastapi import FastAPI, HTTPException
from datetime import datetime

app = FastAPI()

@app.post("/api/articles/ingest")
async def ingest_articles(articles: List[dict]):
    """Receive articles from collection layer"""
    
    stored_count = 0
    
    for article_data in articles:
        # Check duplicate
        existing = db.query(Article).filter(
            Article.url == article_data['url']
        ).first()
        
        if existing:
            continue
        
        # Get or create source
        source = db.query(Source).filter(
            Source.name == article_data['source']
        ).first()
        
        if not source:
            source = Source(
                name=article_data['source'],
                source_type='api',
                credibility_score=0.75
            )
            db.add(source)
            db.flush()
        
        # Store article
        article = Article(
            title=article_data['title'],
            url=article_data['url'],
            source_id=source.id,
            content=article_data.get('content', ''),
            summary=article_data.get('summary', ''),
            published_date=article_data.get('published_date'),
            category=article_data.get('category', 'general')
        )
        db.add(article)
        stored_count += 1
    
    db.commit()
    
    # Trigger ranking async
    asyncio.create_task(rank_new_articles())
    
    return {"stored": stored_count, "processing": True}

@app.get("/api/articles/high-scoring")
async def get_high_scoring_articles(limit: int = 10):
    """Get articles scoring > 65"""
    
    articles = db.query(Article).join(
        ArticleScore
    ).filter(
        ArticleScore.combined_score > 65
    ).order_by(
        ArticleScore.combined_score.desc()
    ).limit(limit).all()
    
    return articles

@app.post("/api/articles/{article_id}/rate")
async def rate_article(article_id: int, interest: int, factuality: int, feedback: str):
    """User rates article - trains model"""
    
    if not (1 <= interest <= 5 and 1 <= factuality <= 5):
        raise HTTPException(status_code=400, detail="Ratings must be 1-5")
    
    rating = ArticleRating(
        article_id=article_id,
        interest_rating=interest,
        factuality_score=factuality,
        feedback_text=feedback,
        model_version='production'
    )
    db.add(rating)
    db.commit()
    
    # Trigger fine-tuning if enough feedback collected
    feedback_count = db.query(ArticleRating).count()
    if feedback_count % 100 == 0:  # Every 100 ratings
        asyncio.create_task(trigger_fine_tuning())
    
    return {"status": "rated"}
```

### F2. Post Suggestion Endpoints

```python
@app.get("/api/suggestions/pending")
async def get_pending_suggestions():
    """Get suggestions awaiting user approval"""
    
    suggestions = db.query(PostSuggestion).filter(
        PostSuggestion.user_approved == None
    ).order_by(
        PostSuggestion.created_at.desc()
    ).all()
    
    return suggestions

@app.post("/api/suggestions/{suggestion_id}/approve")
async def approve_suggestion(suggestion_id: int):
    """Approve suggestion and create post in social media app"""
    
    suggestion = db.query(PostSuggestion).filter(
        PostSuggestion.id == suggestion_id
    ).first()
    
    if not suggestion:
        raise HTTPException(status_code=404, detail="Suggestion not found")
    
    # Create post in social_media_posting database
    scheduled_post = ScheduledPost(
        source='news_curator',
        content_type='news_link',
        custom_headline=suggestion.suggested_headline,
        custom_text=suggestion.suggested_body,
        platforms=suggestion.platforms,
        scheduled_time=datetime.now(),  # Post immediately or delay
        status='pending'
    )
    db.add(scheduled_post)
    
    suggestion.user_approved = True
    suggestion.posted_at = datetime.now()
    
    db.commit()
    
    return {"status": "approved", "post_id": scheduled_post.id}

@app.post("/api/suggestions/{suggestion_id}/reject")
async def reject_suggestion(suggestion_id: int, reason: str):
    """Reject suggestion - provides negative feedback to model"""
    
    suggestion = db.query(PostSuggestion).filter(
        PostSuggestion.id == suggestion_id
    ).first()
    
    article = suggestion.article
    
    # Record negative feedback
    rating = ArticleRating(
        article_id=article.id,
        interest_rating=2,  # Low interest since rejected
        factuality_score=3,
        feedback_text=f"Rejected: {reason}",
        model_version='production'
    )
    db.add(rating)
    
    suggestion.user_approved = False
    suggestion.rejection_reason = reason
    
    db.commit()
    
    return {"status": "rejected"}
```

---

## PART G: DEPLOYMENT & CONFIGURATION

### G1. Requirements.txt

```
fastapi==0.104.1
uvicorn==0.24.0
sqlalchemy==2.0.23
mysql-connector-python==8.2.0
requests==2.31.0
beautifulsoup4==4.12.2
selenium==4.15.2
pytrends==4.9.2
tweepy==4.14.0
ollama==0.0.11
peft==0.7.1
torch==2.1.2
transformers==4.35.2
apscheduler==3.10.4
python-dotenv==1.0.0
pydantic==2.5.0
aiohttp==3.9.1
```

### G2. Environment Configuration

```ini
# .env
NEWSAPI_KEY=your_key_here
TWITTER_API_KEY=your_key_here
TWITTER_API_SECRET=your_secret_here
TWITTER_BEARER_TOKEN=your_token_here

DATABASE_HOST=your_droplet_ip
DATABASE_USER=root
DATABASE_PASSWORD=your_password
DATABASE_NAME=social_media_posting

OLLAMA_URL=http://localhost:11434
OLLAMA_MODEL=llama2

GOOGLE_DRIVE_CREDENTIALS=/path/to/credentials.json

COLLECTION_SCHEDULE_6AM=true
COLLECTION_SCHEDULE_7AM=true
COLLECTION_SCHEDULE_8AM=true
```

### G3. Systemd Service

```ini
# /etc/systemd/system/news-curator.service
[Unit]
Description=News Curator Service
After=network.target mysql.service

[Service]
Type=notify
User=www-data
WorkingDirectory=/home/news-curator
ExecStart=/home/news-curator/venv/bin/uvicorn app.main:app \
    --host 0.0.0.0 \
    --port 8001 \
    --workers 2

Restart=always
RestartSec=10
StandardOutput=append:/var/log/news-curator/app.log
StandardError=append:/var/log/news-curator/error.log

[Install]
WantedBy=multi-user.target
```

---

## Summary

This complete technical specification provides everything needed to build an integrated news curation system that:

1. **Collects** articles from 6+ sources daily
2. **Analyzes** with local LLM (Ollama) - no API costs
3. **Learns** from user feedback and fine-tunes with LoRA
4. **Suggests** high-quality posts to user dashboard
5. **Integrates** with social media posting app for distribution
6. **Scales** to handle 100+ articles/day with proven hardware

Total cost: $7/month (shared droplet) + local GPU resources.

The system is designed for gradual rollout:
- **Phase 1:** Basic collection + ranking
- **Phase 2:** Post suggestions + approval workflow
- **Phase 3:** LoRA fine-tuning with historical data
- **Phase 4:** Auto-posting for breaking news (after trust established)