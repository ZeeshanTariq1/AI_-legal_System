from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Query, Depends
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import uvicorn
import os
import hashlib
import json
import math
from datetime import datetime
from typing import List, Dict, Any, Optional
import pypdf
from pymongo import MongoClient, ASCENDING, DESCENDING, TEXT
import aiofiles
from bson import ObjectId
import re
import torch
from transformers import pipeline, AutoTokenizer, AutoModelForSeq2SeqLM, AutoModelForQuestionAnswering
import logging

# ============================================
# SETUP LOGGING
# ============================================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ============================================
# GLOBAL VARIABLES
# ============================================
db = None
users = None
laws = None
sections = None
queries = None
vectors = None

# LLM Models
qa_pipeline = None
summarizer = None
tokenizer = None
model = None

# ============================================
# HELPER FUNCTIONS
# ============================================

def hash_password(password: str) -> str:
    """Hash password using SHA256"""
    return hashlib.sha256(password.encode()).hexdigest()

def create_vector_embedding(text: str, vector_size: int = 384) -> List[float]:
    """
    Create vector embedding using sentence-transformers
    """
    try:
        # Use a local sentence transformer model
        from sentence_transformers import SentenceTransformer
        
        # Load model (cached after first load)
        if not hasattr(create_vector_embedding, "model"):
            logger.info("Loading sentence transformer model...")
            create_vector_embedding.model = SentenceTransformer('all-MiniLM-L6-v2')
        
        # Generate embedding
        embedding = create_vector_embedding.model.encode(text)
        return embedding.tolist()
    
    except ImportError:
        logger.warning("sentence-transformers not installed, using fallback embedding")
        # Fallback to hash-based method
        hash_str = hashlib.sha256(text.encode()).hexdigest()
        vector = []
        for i in range(0, min(len(hash_str), vector_size * 2), 2):
            hex_pair = hash_str[i:i+2]
            value = (int(hex_pair, 16) / 255.0) * 2 - 1
            vector.append(value)
        
        while len(vector) < vector_size:
            vector.append(0.0)
        
        return vector[:vector_size]
    except Exception as e:
        logger.error(f"Error creating embedding: {e}")
        # Return zero vector as fallback
        return [0.0] * vector_size

def cosine_similarity(vec1: List[float], vec2: List[float]) -> float:
    """Calculate cosine similarity between two vectors"""
    if len(vec1) != len(vec2):
        return 0.0
    
    dot_product = sum(a * b for a, b in zip(vec1, vec2))
    norm1 = math.sqrt(sum(a * a for a in vec1))
    norm2 = math.sqrt(sum(b * b for b in vec2))
    
    if norm1 == 0 or norm2 == 0:
        return 0.0
    
    return dot_product / (norm1 * norm2)

def extract_text_from_pdf(file_path: str) -> str:
    """Extract text from PDF file"""
    text = ""
    try:
        with open(file_path, 'rb') as file:
            pdf = pypdf.PdfReader(file)
            for page in pdf.pages:
                page_text = page.extract_text()
                if page_text:
                    text += page_text + "\n"
        return text
    except Exception as e:
        raise HTTPException(400, f"Error reading PDF: {str(e)}")

def parse_legal_document(text: str) -> List[Dict[str, Any]]:
    """Parse legal text into sections"""
    sections = []
    
    # Patterns for legal document sections
    patterns = [
        r'(?i)^\s*(section|article|§|clause|rule)\s+(\d+[A-Z]*)',
        r'^(\d+[A-Z]*)\.',
        r'(?i)^\s*CHAPTER\s+(\d+)',
        r'^§+\s*(\d+[A-Z]*)',
    ]
    
    lines = text.split('\n')
    current_section = None
    current_content = []
    current_title = ""
    
    for line in lines:
        line = line.strip()
        if not line:
            continue
        
        # Check if line starts a new section
        section_found = False
        section_number = None
        
        for pattern in patterns:
            match = re.match(pattern, line)
            if match:
                section_found = True
                if len(match.groups()) > 1:
                    section_number = match.group(2)
                else:
                    section_number = match.group(1)
                break
        
        if section_found:
            # Save previous section if exists
            if current_section is not None and current_content:
                sections.append({
                    'section_number': current_section,
                    'title': current_title[:200] if current_title else f"Section {current_section}",
                    'content': ' '.join(current_content),
                })
            
            # Start new section
            current_section = section_number
            current_content = [line]
            # Try to extract title from the line
            title_part = re.sub(r'(?i)^\s*(section|article|§|clause|rule)\s+(\d+[A-Z]*)\s*', '', line)
            title_part = re.sub(r'^(\d+[A-Z]*)\.\s*', '', title_part)
            current_title = title_part.strip()
        elif current_section is not None:
            current_content.append(line)
    
    # Add the last section
    if current_section is not None and current_content:
        sections.append({
            'section_number': current_section,
            'title': current_title[:200] if current_title else f"Section {current_section}",
            'content': ' '.join(current_content),
        })
    
    # If no sections found, split by paragraphs
    if not sections and text.strip():
        paragraphs = [p.strip() for p in text.split('\n\n') if p.strip()]
        for i, para in enumerate(paragraphs[:50]):
            if para:
                sections.append({
                    'section_number': str(i + 1),
                    'title': para[:100] + '...' if len(para) > 100 else para,
                    'content': para,
                })
    
    return sections

def initialize_llm_models():
    """Initialize LLM models for Q&A and summarization"""
    global qa_pipeline, summarizer, tokenizer, model
    
    try:
        logger.info("Initializing LLM models...")
        
        # Option 1: Use smaller, faster models for local deployment
        # For Question Answering
        try:
            qa_pipeline = pipeline(
                "question-answering",
                model="distilbert-base-cased-distilled-squad",
                tokenizer="distilbert-base-cased"
            )
            logger.info("✅ QA model loaded successfully")
        except Exception as e:
            logger.warning(f"Could not load QA model: {e}. Using fallback.")
            qa_pipeline = None
        
        # For Summarization
        try:
            summarizer = pipeline(
                "summarization",
                model="sshleifer/distilbart-cnn-12-6",
                tokenizer="sshleifer/distilbart-cnn-12-6"
            )
            logger.info("✅ Summarization model loaded successfully")
        except Exception as e:
            logger.warning(f"Could not load summarizer: {e}")
            summarizer = None
        
        # For general text generation (if needed)
        try:
            tokenizer = AutoTokenizer.from_pretrained("google/flan-t5-small")
            model = AutoModelForSeq2SeqLM.from_pretrained("google/flan-t5-small")
            logger.info("✅ Text generation model loaded successfully")
        except Exception as e:
            logger.warning(f"Could not load text generation model: {e}")
            tokenizer = None
            model = None
            
    except Exception as e:
        logger.error(f"Error initializing LLM models: {e}")
        logger.info("⚠️  Using rule-based fallback for AI responses")

def generate_llm_answer(question: str, context: str) -> str:
    """Generate answer using LLM"""
    try:
        # Check if we have QA pipeline
        if qa_pipeline is not None:
            try:
                # Use QA pipeline
                result = qa_pipeline(
                    question=question,
                    context=context,
                    max_answer_len=200,
                    max_question_len=100,
                    max_seq_len=512
                )
                
                if result and 'answer' in result:
                    answer = result['answer']
                    score = result.get('score', 0.0)
                    
                    # Format the answer professionally
                    formatted_answer = f"""
**AI Legal Analysis**

**Question:** {question}

**Answer:** {answer}

**Confidence Score:** {score:.2%}

**Source Context:** Based on the provided legal document sections.

**Disclaimer:** This AI-generated analysis is for informational purposes only and should not be considered legal advice. Always consult with a qualified legal professional for specific legal matters.
"""
                    return formatted_answer
            except Exception as e:
                logger.warning(f"QA pipeline error: {e}")
        
        # Fallback: Use summarization model
        if summarizer is not None and len(context) > 100:
            try:
                # Summarize the context
                summary = summarizer(
                    context,
                    max_length=150,
                    min_length=50,
                    do_sample=False
                )[0]['summary_text']
                
                # Use text generation model if available
                if tokenizer and model:
                    input_text = f"Question: {question}\nContext: {summary}\nAnswer:"
                    inputs = tokenizer(input_text, return_tensors="pt", max_length=512, truncation=True)
                    outputs = model.generate(
                        **inputs,
                        max_length=200,
                        min_length=50,
                        num_beams=4,
                        temperature=0.7
                    )
                    answer = tokenizer.decode(outputs[0], skip_special_tokens=True)
                else:
                    answer = f"Based on the document: {summary}"
                
                return f"""
**AI Legal Analysis**

**Question:** {question}

**Answer:** {answer}

**Analysis Method:** Document summarization and inference

**Disclaimer:** This AI-generated analysis is for informational purposes only. Consult a legal professional for advice.
"""
            except Exception as e:
                logger.warning(f"Summarization error: {e}")
        
        # Final fallback: rule-based response
        return generate_rule_based_answer(question, context)
        
    except Exception as e:
        logger.error(f"Error in generate_llm_answer: {e}")
        return generate_rule_based_answer(question, context)

def generate_rule_based_answer(question: str, context: str) -> str:
    """Generate rule-based answer as fallback"""
    question_lower = question.lower()
    
    if any(word in question_lower for word in ['what is', 'define', 'meaning']):
        answer = f"This appears to be a definitional question. Based on the context provided, this term relates to legal concepts discussed in the documents."
    elif any(word in question_lower for word in ['how to', 'procedure', 'process']):
        answer = f"The documents outline procedures and processes. Based on the context, relevant steps and requirements are described."
    elif any(word in question_lower for word in ['can i', 'may i', 'allowed', 'permitted']):
        answer = f"Regarding permissions and allowances, the legal documents specify conditions and restrictions that apply."
    elif any(word in question_lower for word in ['penalty', 'punishment', 'fine', 'sentence']):
        answer = f"The documents discuss penalties and consequences for violations, including specific provisions as outlined."
    elif any(word in question_lower for word in ['require', 'requirement', 'must', 'shall']):
        answer = f"Legal requirements and obligations are specified in the documents, including mandatory provisions."
    else:
        answer = f"Based on the provided legal context, this question relates to aspects covered in the legal documents."
    
    return f"""
**AI Legal Analysis**

**Question:** {question}

**Answer:** {answer}

**Context Used:** The response is based on analysis of relevant legal document sections.

**Method:** Rule-based inference from document patterns

**Disclaimer:** This is an automated analysis. For legal advice, consult a qualified attorney.
"""

# ============================================
# LIFESPAN MANAGER
# ============================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan context manager for startup and shutdown events
    """
    # Startup code
    print("\n" + "="*70)
    print("🚀 LEGAL RAG SYSTEM WITH LLM INTEGRATION")
    print("="*70)
    
    global db, users, laws, sections, queries, vectors
    
    # Initialize LLM models
    initialize_llm_models()
    
    # Try to connect to MongoDB
    try:
        print("🔄 Attempting to connect to MongoDB...")
        client = MongoClient("mongodb://localhost:27017/", 
                           serverSelectionTimeoutMS=5000,
                           connectTimeoutMS=3000,
                           socketTimeoutMS=3000)
        
        client.admin.command('ping')
        print("✅ MongoDB Server is reachable!")
        
        db_name = "legal_rag_db"
        db_conn = client[db_name]
        print(f"✅ Using database: {db_name}")
        
        db = db_conn
        users = db.users
        laws = db.laws
        sections = db.sections
        queries = db.queries
        vectors = db.vectors
        
        # Create indexes
        print("🔄 Creating database indexes...")
        try:
            users.create_index([("email", ASCENDING)], unique=True)
            laws.create_index([("title", TEXT), ("description", TEXT)], default_language="english")
            sections.create_index([("content", TEXT)], default_language="english")
            sections.create_index([("law_id", ASCENDING)])
            vectors.create_index([("section_id", ASCENDING)])
            queries.create_index([("timestamp", DESCENDING)])
            print("✅ Database indexes created!")
        except Exception as e:
            print(f"⚠️  Index creation warning: {e}")
        
        # List collections
        print("📁 Collections in database:")
        for collection_name in db.list_collection_names():
            count = db[collection_name].count_documents({})
            print(f"   - {collection_name}: {count} documents")
        
    except Exception as e:
        print(f" MongoDB Error: {e}")
        print("  Switching to file-based storage...")
    
    database_status = "MongoDB Connected" if db is not None else "File-based Storage"
    print(f" Database: {database_status}")
    
    # Check LLM status
    if qa_pipeline or summarizer:
        print(" AI Models: ✅ Loaded (Transformers/Hugging Face)")
    else:
        print(" AI Models: ⚠️  Using rule-based fallback")
    
    print(" API Server: http://localhost:8000")
    print(" API Documentation: http://localhost:8000/docs")
    print("="*70 + "\n")
    
    # Create default admin user
    try:
        if db is not None:
            admin = users.find_one({"email": "admin@legal.com"})
            if not admin:
                users.insert_one({
                    "username": "admin",
                    "email": "admin@legal.com",
                    "full_name": "System Administrator",
                    "password": hash_password("admin123"),
                    "role": "admin",
                    "created_at": datetime.utcnow(),
                    "updated_at": datetime.utcnow()
                })
                print(" Admin user created: admin@legal.com / admin123")
            else:
                print(" Admin user already exists")
        else:
            # File-based storage code...
            pass
    except Exception as e:
        print(f"  Could not create admin user: {e}")
    
    # App runs here
    yield
    
    # Shutdown code
    print("\n🔴 Shutting down Legal RAG System...")

# ============================================
# APP INITIALIZATION
# ============================================

app = FastAPI(
    title="Legal RAG System with LLM",
    description="Advanced Legal Document Search & AI Q&A System with Transformer Models",
    version="6.0.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Create directories
os.makedirs("uploads", exist_ok=True)
os.makedirs("data", exist_ok=True)

# ============================================
# API ENDPOINTS
# ============================================

@app.get("/")
async def root():
    return {
        "message": "Legal RAG System API with LLM",
        "version": "6.0.0",
        "status": "running",
        "database": "mongodb" if db is not None else "file-based",
        "ai_models": {
            "qa": "loaded" if qa_pipeline else "fallback",
            "summarization": "loaded" if summarizer else "fallback"
        },
        "features": ["PDF Upload", "Semantic Search", "LLM Q&A", "Document Analysis"]
    }

@app.get("/api/health")
async def health_check():
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "database": "connected" if db is not None else "file-based",
        "ai_models": {
            "qa": "available" if qa_pipeline else "unavailable",
            "summarization": "available" if summarizer else "unavailable"
        }
    }

# ============ AUTHENTICATION ============

@app.post("/api/auth/register")
async def register_user(
    username: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    full_name: str = Form("")
):
    """Register a new user"""
    try:
        if db is not None:
            # Check if user exists (case-insensitive)
            existing = users.find_one({
                "$or": [
                    {"email": email.lower()},
                    {"username": username}
                ]
            })
            if existing:
                raise HTTPException(400, "User already exists with this email or username")
            
            user = {
                "username": username,
                "email": email.lower(),
                "full_name": full_name,
                "password": hash_password(password),
                "role": "user",
                "created_at": datetime.utcnow(),
                "updated_at": datetime.utcnow()
            }
            
            result = users.insert_one(user)
            user_id = str(result.inserted_id)
            
            return {
                "message": "Registration successful",
                "user_id": user_id,
                "username": username
            }
        else:
            # File-based storage
            users_file = "data/users.json"
            users_data = []
            if os.path.exists(users_file):
                with open(users_file, 'r', encoding='utf-8') as f:
                    users_data = json.load(f)
            
            # Check if exists
            for user in users_data:
                if user["email"].lower() == email.lower() or user["username"] == username:
                    raise HTTPException(400, "User already exists")
            
            user_id = str(len(users_data) + 1)
            user = {
                "id": user_id,
                "username": username,
                "email": email.lower(),
                "full_name": full_name,
                "password": hash_password(password),
                "role": "user",
                "created_at": datetime.utcnow().isoformat()
            }
            users_data.append(user)
            
            # Ensure data directory exists
            os.makedirs("data", exist_ok=True)
            with open(users_file, 'w', encoding='utf-8') as f:
                json.dump(users_data, f, indent=2, ensure_ascii=False)
            
            return {
                "message": "Registration successful",
                "user_id": user_id,
                "username": username
            }
            
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Registration failed: {str(e)}")

@app.post("/api/auth/login")
async def login_user(
    email: str = Form(...),
    password: str = Form(...)
):
    """User login"""
    try:
        hashed_password = hash_password(password)
        
        if db is not None:
            # Find user by email (case-insensitive)
            user = users.find_one({"email": email.lower()})
            if not user:
                raise HTTPException(400, "Invalid email or password")
            
            # Check password
            if user["password"] != hashed_password:
                raise HTTPException(400, "Invalid email or password")
            
            user_id = str(user["_id"])
            username = user["username"]
        else:
            # File-based storage
            users_file = "data/users.json"
            if not os.path.exists(users_file):
                raise HTTPException(400, "Invalid email or password")
            
            with open(users_file, 'r', encoding='utf-8') as f:
                users_data = json.load(f)
            
            user = None
            for u in users_data:
                if u["email"].lower() == email.lower() and u["password"] == hashed_password:
                    user = u
                    break
            
            if not user:
                raise HTTPException(400, "Invalid email or password")
            
            user_id = user["id"]
            username = user["username"]
        
        return {
            "message": "Login successful",
            "user_id": user_id,
            "username": username
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Login failed: {str(e)}")

# ============ DOCUMENT MANAGEMENT ============

@app.post("/api/documents/upload")
async def upload_document(
    file: UploadFile = File(...),
    title: str = Form(""),
    category: str = Form("Legal"),
    jurisdiction: str = Form("Pakistan"),
    year: int = Form(None),
    description: str = Form("")
):
    """Upload and process legal PDF document"""
    try:
        # Validate file
        if not file.filename.lower().endswith('.pdf'):
            raise HTTPException(400, "Only PDF files are allowed")
        
        # Save file
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_filename = file.filename.replace(" ", "_")
        file_path = f"uploads/{timestamp}_{safe_filename}"
        
        async with aiofiles.open(file_path, 'wb') as f:
            content = await file.read()
            await f.write(content)
        
        # Extract text from PDF
        text = extract_text_from_pdf(file_path)
        
        # Parse into sections
        sections_list = parse_legal_document(text)
        
        # Create document record
        if db is not None:
            law = {
                "title": title or file.filename.replace('.pdf', ''),
                "original_filename": file.filename,
                "file_path": file_path,
                "category": category,
                "jurisdiction": jurisdiction,
                "year": year or datetime.now().year,
                "description": description,
                "text_preview": text[:500] + "..." if len(text) > 500 else text,
                "full_text": text,
                "sections_count": len(sections_list),
                "file_size": len(content),
                "created_at": datetime.utcnow(),
                "updated_at": datetime.utcnow()
            }
            
            result = laws.insert_one(law)
            law_id = str(result.inserted_id)
            
            # Save sections and vectors
            for i, section in enumerate(sections_list):
                # Save section
                section_doc = {
                    "law_id": law_id,
                    "section_number": section.get('section_number', str(i + 1)),
                    "title": section.get('title', f"Section {i + 1}"),
                    "content": section['content'],
                    "order": i,
                    "created_at": datetime.utcnow()
                }
                
                section_result = sections.insert_one(section_doc)
                section_id = str(section_result.inserted_id)
                
                # Create and save vector embedding
                vector = create_vector_embedding(section['content'])
                vector_doc = {
                    "section_id": section_id,
                    "law_id": law_id,
                    "vector": vector,
                    "created_at": datetime.utcnow()
                }
                vectors.insert_one(vector_doc)
        else:
            # File-based storage
            laws_file = "data/laws.json"
            sections_file = "data/sections.json"
            vectors_file = "data/vectors.json"
            
            # Load existing data
            laws_data = []
            if os.path.exists(laws_file):
                with open(laws_file, 'r', encoding='utf-8') as f:
                    laws_data = json.load(f)
            
            sections_data = []
            if os.path.exists(sections_file):
                with open(sections_file, 'r', encoding='utf-8') as f:
                    sections_data = json.load(f)
            
            vectors_data = []
            if os.path.exists(vectors_file):
                with open(vectors_file, 'r', encoding='utf-8') as f:
                    vectors_data = json.load(f)
            
            # Create law
            law_id = str(len(laws_data) + 1)
            law = {
                "id": law_id,
                "title": title or file.filename.replace('.pdf', ''),
                "original_filename": file.filename,
                "file_path": file_path,
                "category": category,
                "jurisdiction": jurisdiction,
                "year": year or datetime.now().year,
                "description": description,
                "sections_count": len(sections_list),
                "file_size": len(content),
                "created_at": datetime.utcnow().isoformat()
            }
            laws_data.append(law)
            
            # Save sections and vectors
            for i, section in enumerate(sections_list):
                section_id = str(len(sections_data) + 1)
                
                # Save section
                section_doc = {
                    "id": section_id,
                    "law_id": law_id,
                    "section_number": section.get('section_number', str(i + 1)),
                    "title": section.get('title', f"Section {i + 1}"),
                    "content": section['content'],
                    "order": i
                }
                sections_data.append(section_doc)
                
                # Save vector
                vector = create_vector_embedding(section['content'])
                vector_doc = {
                    "id": str(len(vectors_data) + 1),
                    "section_id": section_id,
                    "law_id": law_id,
                    "vector": vector
                }
                vectors_data.append(vector_doc)
            
            # Save all data
            with open(laws_file, 'w', encoding='utf-8') as f:
                json.dump(laws_data, f, indent=2, ensure_ascii=False)
            with open(sections_file, 'w', encoding='utf-8') as f:
                json.dump(sections_data, f, indent=2, ensure_ascii=False)
            with open(vectors_file, 'w', encoding='utf-8') as f:
                json.dump(vectors_data, f, indent=2, ensure_ascii=False)
        
        return {
            "message": "Document uploaded successfully",
            "document_id": law_id,
            "title": law["title"],
            "sections": len(sections_list),
            "file_size": len(content),
            "file_path": file_path
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Upload failed: {str(e)}")

@app.get("/api/documents")
async def get_documents(
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=100),
    category: Optional[str] = None
):
    """Get all documents with pagination"""
    try:
        if db is not None:
            # Build query
            query = {}
            if category:
                query["category"] = category
            
            # Calculate pagination
            skip = (page - 1) * limit
            
            # Get documents
            documents = list(laws.find(query).sort("created_at", DESCENDING).skip(skip).limit(limit))
            total = laws.count_documents(query)
            
            # Convert ObjectId to string
            for doc in documents:
                doc["id"] = str(doc["_id"])
                del doc["_id"]
                if "full_text" in doc:
                    del doc["full_text"]
        else:
            # File-based
            laws_file = "data/laws.json"
            if not os.path.exists(laws_file):
                return {
                    "documents": [],
                    "page": page,
                    "limit": limit,
                    "total": 0,
                    "pages": 0
                }
            
            with open(laws_file, 'r', encoding='utf-8') as f:
                all_docs = json.load(f)
            
            # Filter by category if specified
            if category:
                all_docs = [doc for doc in all_docs if doc.get("category") == category]
            
            total = len(all_docs)
            skip = (page - 1) * limit
            documents = all_docs[skip:skip + limit]
        
        return {
            "documents": documents,
            "page": page,
            "limit": limit,
            "total": total,
            "pages": (total + limit - 1) // limit
        }
    except Exception as e:
        raise HTTPException(500, f"Failed to get documents: {str(e)}")

@app.get("/api/documents/{doc_id}")
async def get_document(doc_id: str):
    """Get a single document by ID"""
    try:
        if db is not None:
            document = laws.find_one({"_id": ObjectId(doc_id)})
            if not document:
                raise HTTPException(404, "Document not found")
            
            document["id"] = str(document["_id"])
            del document["_id"]
            
            # Get sections for this document
            sections_list = list(sections.find({"law_id": doc_id}))
            document["sections"] = [
                {
                    "id": str(sec["_id"]),
                    "section_number": sec.get("section_number"),
                    "title": sec.get("title"),
                    "content_preview": sec.get("content", "")[:200] + "..." if len(sec.get("content", "")) > 200 else sec.get("content", "")
                }
                for sec in sections_list
            ]
        else:
            # File-based
            laws_file = "data/laws.json"
            sections_file = "data/sections.json"
            
            if not os.path.exists(laws_file):
                raise HTTPException(404, "Document not found")
            
            with open(laws_file, 'r', encoding='utf-8') as f:
                all_docs = json.load(f)
            
            document = next((doc for doc in all_docs if doc["id"] == doc_id), None)
            if not document:
                raise HTTPException(404, "Document not found")
            
            # Get sections
            if os.path.exists(sections_file):
                with open(sections_file, 'r', encoding='utf-8') as f:
                    all_sections = json.load(f)
                
                document_sections = [sec for sec in all_sections if sec["law_id"] == doc_id]
                document["sections"] = [
                    {
                        "id": sec["id"],
                        "section_number": sec.get("section_number"),
                        "title": sec.get("title"),
                        "content_preview": sec.get("content", "")[:200] + "..." if len(sec.get("content", "")) > 200 else sec.get("content", "")
                    }
                    for sec in document_sections
                ]
        
        return document
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to get document: {str(e)}")

@app.delete("/api/documents/{doc_id}")
async def delete_document(doc_id: str):
    """Delete a document and its associated sections and vectors"""
    try:
        if db is not None:
            # Delete document
            result = laws.delete_one({"_id": ObjectId(doc_id)})
            if result.deleted_count == 0:
                raise HTTPException(404, "Document not found")
            
            # Delete associated sections
            sections.delete_many({"law_id": doc_id})
            
            # Delete associated vectors
            vectors.delete_many({"law_id": doc_id})
            
            return {"message": "Document deleted successfully"}
        else:
            # File-based deletion
            laws_file = "data/laws.json"
            sections_file = "data/sections.json"
            vectors_file = "data/vectors.json"
            
            if os.path.exists(laws_file):
                with open(laws_file, 'r', encoding='utf-8') as f:
                    laws_data = json.load(f)
                
                # Find and remove document
                original_count = len(laws_data)
                laws_data = [doc for doc in laws_data if doc["id"] != doc_id]
                
                if len(laws_data) == original_count:
                    raise HTTPException(404, "Document not found")
                
                # Save updated laws
                with open(laws_file, 'w', encoding='utf-8') as f:
                    json.dump(laws_data, f, indent=2, ensure_ascii=False)
                
                # Remove sections
                if os.path.exists(sections_file):
                    with open(sections_file, 'r', encoding='utf-8') as f:
                        sections_data = json.load(f)
                    
                    sections_data = [sec for sec in sections_data if sec["law_id"] != doc_id]
                    
                    with open(sections_file, 'w', encoding='utf-8') as f:
                        json.dump(sections_data, f, indent=2, ensure_ascii=False)
                
                # Remove vectors
                if os.path.exists(vectors_file):
                    with open(vectors_file, 'r', encoding='utf-8') as f:
                        vectors_data = json.load(f)
                    
                    vectors_data = [vec for vec in vectors_data if vec["law_id"] != doc_id]
                    
                    with open(vectors_file, 'w', encoding='utf-8') as f:
                        json.dump(vectors_data, f, indent=2, ensure_ascii=False)
                
                return {"message": "Document deleted successfully"}
            else:
                raise HTTPException(404, "Document not found")
                
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to delete document: {str(e)}")

# ============ SEARCH FUNCTIONALITY ============

@app.get("/api/search")
async def search_documents(
    q: str = Query(..., min_length=2, description="Search query"),
    search_type: str = Query("hybrid", description="Search type: text, vector, or hybrid"),
    category: Optional[str] = Query(None, description="Filter by category"),
    limit: int = Query(20, ge=1, le=100, description="Number of results")
):
    """Search legal documents"""
    try:
        results = []
        
        # TEXT SEARCH
        if search_type in ["text", "hybrid"]:
            if db is not None:
                # MongoDB text search
                text_query = {"$text": {"$search": q}}
                if category:
                    text_query["category"] = category
                
                text_results = list(sections.find(text_query).limit(limit * 2))
                
                for section in text_results:
                    # Get law info
                    law = laws.find_one({"_id": ObjectId(section["law_id"])})
                    
                    result = {
                        "id": str(section["_id"]),
                        "section_number": section.get("section_number", "N/A"),
                        "title": section.get("title", ""),
                        "content": section.get("content", "")[:300] + "...",
                        "law_title": law.get("title", "Unknown") if law else "Unknown",
                        "category": law.get("category", "Legal") if law else "Legal",
                        "score": 1.0,
                        "search_type": "text"
                    }
                    results.append(result)
            else:
                # File-based text search
                sections_file = "data/sections.json"
                laws_file = "data/laws.json"
                
                if os.path.exists(sections_file) and os.path.exists(laws_file):
                    with open(sections_file, 'r', encoding='utf-8') as f:
                        all_sections = json.load(f)
                    with open(laws_file, 'r', encoding='utf-8') as f:
                        all_laws = json.load(f)
                    
                    # Search in sections
                    query_lower = q.lower()
                    for section in all_sections:
                        if query_lower in section.get("content", "").lower():
                            # Find corresponding law
                            law = next((l for l in all_laws if l["id"] == section["law_id"]), None)
                            
                            # Apply category filter
                            if category and law and law.get("category") != category:
                                continue
                            
                            result = {
                                "id": section["id"],
                                "section_number": section.get("section_number", "N/A"),
                                "title": section.get("title", ""),
                                "content": section.get("content", "")[:300] + "...",
                                "law_title": law.get("title", "Unknown") if law else "Unknown",
                                "category": law.get("category", "Legal") if law else "Legal",
                                "score": 1.0,
                                "search_type": "text"
                            }
                            results.append(result)
        
        # VECTOR SEARCH
        if search_type in ["vector", "hybrid"]:
            # Create query vector
            query_vector = create_vector_embedding(q)
            
            if db is not None:
                # Get all vectors
                all_vectors = list(vectors.find().limit(limit * 3))
                
                scored_items = []
                for vec_doc in all_vectors:
                    # Calculate similarity
                    similarity = cosine_similarity(query_vector, vec_doc["vector"])
                    
                    if similarity > 0.1:  # Threshold
                        # Get section
                        section = sections.find_one({"_id": ObjectId(vec_doc["section_id"])})
                        if section:
                            # Get law
                            law = laws.find_one({"_id": ObjectId(section["law_id"])})
                            
                            # Apply category filter
                            if category and law and law.get("category") != category:
                                continue
                            
                            scored_items.append({
                                "section": section,
                                "law": law,
                                "score": similarity
                            })
                
                # Sort by score
                scored_items.sort(key=lambda x: x["score"], reverse=True)
                
                for item in scored_items[:limit]:
                    result = {
                        "id": str(item["section"]["_id"]),
                        "section_number": item["section"].get("section_number", "N/A"),
                        "title": item["section"].get("title", ""),
                        "content": item["section"].get("content", "")[:300] + "...",
                        "law_title": item["law"].get("title", "Unknown") if item["law"] else "Unknown",
                        "category": item["law"].get("category", "Legal") if item["law"] else "Legal",
                        "score": item["score"],
                        "search_type": "vector"
                    }
                    results.append(result)
            else:
                # File-based vector search
                vectors_file = "data/vectors.json"
                sections_file = "data/sections.json"
                laws_file = "data/laws.json"
                
                if os.path.exists(vectors_file) and os.path.exists(sections_file) and os.path.exists(laws_file):
                    with open(vectors_file, 'r', encoding='utf-8') as f:
                        all_vectors = json.load(f)
                    with open(sections_file, 'r', encoding='utf-8') as f:
                        all_sections = json.load(f)
                    with open(laws_file, 'r', encoding='utf-8') as f:
                        all_laws = json.load(f)
                    
                    scored_items = []
                    for vec_doc in all_vectors:
                        if "vector" in vec_doc:
                            similarity = cosine_similarity(query_vector, vec_doc["vector"])
                            
                            if similarity > 0.1:
                                # Find section
                                section = next((s for s in all_sections if s["id"] == vec_doc["section_id"]), None)
                                if section:
                                    # Find law
                                    law = next((l for l in all_laws if l["id"] == section["law_id"]), None)
                                    
                                    # Apply category filter
                                    if category and law and law.get("category") != category:
                                        continue
                                    
                                    scored_items.append({
                                        "section": section,
                                        "law": law,
                                        "score": similarity
                                    })
                    
                    # Sort by score
                    scored_items.sort(key=lambda x: x["score"], reverse=True)
                    
                    for item in scored_items[:limit]:
                        result = {
                            "id": item["section"]["id"],
                            "section_number": item["section"].get("section_number", "N/A"),
                            "title": item["section"].get("title", ""),
                            "content": item["section"].get("content", "")[:300] + "...",
                            "law_title": item["law"].get("title", "Unknown") if item["law"] else "Unknown",
                            "category": item["law"].get("category", "Legal") if item["law"] else "Legal",
                            "score": item["score"],
                            "search_type": "vector"
                        }
                        results.append(result)
        
        # Remove duplicates
        seen_ids = set()
        unique_results = []
        for result in results:
            if result["id"] not in seen_ids:
                seen_ids.add(result["id"])
                unique_results.append(result)
        
        # Sort by score (descending)
        unique_results.sort(key=lambda x: x["score"], reverse=True)
        
        # Log query
        if db is not None:
            queries.insert_one({
                "query": q,
                "search_type": search_type,
                "results_count": len(unique_results[:limit]),
                "timestamp": datetime.utcnow()
            })
        
        return {
            "query": q,
            "results": unique_results[:limit],
            "count": len(unique_results[:limit]),
            "search_type": search_type
        }
        
    except Exception as e:
        raise HTTPException(500, f"Search failed: {str(e)}")

# ============ ENHANCED SEARCH WITH RERANKING ============

@app.get("/api/search/advanced")
async def advanced_search(
    q: str = Query(..., min_length=2),
    search_type: str = Query("hybrid"),
    category: Optional[str] = None,
    jurisdiction: Optional[str] = None,
    year_from: Optional[int] = Query(None),
    year_to: Optional[int] = Query(None),
    limit: int = Query(20, ge=1, le=100)
):
    """Advanced search with multiple filters and reranking"""
    try:
        # First, get basic search results
        basic_results = await search_documents(
            q=q, 
            search_type=search_type, 
            category=category, 
            limit=limit * 2
        )
        
        results = basic_results["results"]
        
        # Apply additional filters
        filtered_results = []
        for result in results:
            # Get full document info for filtering
            if db is not None:
                section = sections.find_one({"_id": ObjectId(result["id"])})
                if section:
                    law = laws.find_one({"_id": ObjectId(section["law_id"])})
                    if law:
                        # Apply jurisdiction filter
                        if jurisdiction and law.get("jurisdiction") != jurisdiction:
                            continue
                        
                        # Apply year filter
                        if year_from and law.get("year", 0) < year_from:
                            continue
                        if year_to and law.get("year", 0) > year_to:
                            continue
                        
                        # Add additional metadata
                        result["jurisdiction"] = law.get("jurisdiction")
                        result["year"] = law.get("year")
                        result["document_description"] = law.get("description", "")[:200]
                        
                        filtered_results.append(result)
            else:
                # File-based filtering would go here
                filtered_results.append(result)
        
        # Rerank using LLM if available
        if qa_pipeline and len(filtered_results) > 1:
            try:
                # Use LLM to score relevance
                for result in filtered_results[:10]:  # Limit to top 10 for performance
                    context = result.get("content", "")[:500]  # Use first 500 chars
                    try:
                        qa_result = qa_pipeline(
                            question=q,
                            context=context,
                            max_answer_len=50,
                            max_question_len=100,
                            max_seq_len=384,
                            handle_impossible_answer=True
                        )
                        # Boost score based on LLM confidence
                        if 'score' in qa_result:
                            result["llm_score"] = qa_result['score']
                            result["score"] = (result.get("score", 0) + qa_result['score']) / 2
                    except:
                        pass
                
                # Sort by combined score
                filtered_results.sort(
                    key=lambda x: x.get("llm_score", x.get("score", 0)), 
                    reverse=True
                )
            except Exception as e:
                logger.warning(f"LLM reranking error: {e}")
        
        return {
            "query": q,
            "results": filtered_results[:limit],
            "count": len(filtered_results[:limit]),
            "search_type": search_type,
            "filters_applied": {
                "category": category,
                "jurisdiction": jurisdiction,
                "year_range": f"{year_from}-{year_to}" if year_from or year_to else None
            }
        }
        
    except Exception as e:
        raise HTTPException(500, f"Advanced search failed: {str(e)}")

# ============ ENHANCED RAG Q&A WITH LLM ============

@app.get("/api/rag/ask")
async def ask_question(
    question: str = Query(..., min_length=3),
    detailed: bool = Query(False, description="Return detailed analysis with citations"),
    max_context_length: int = Query(2000, ge=500, le=5000, description="Max context length in characters")
):
    """Ask a legal question using RAG with LLM"""
    try:
        # Search for relevant content
        search_results = await search_documents(
            q=question, 
            search_type="hybrid", 
            limit=8  # Get more results for better context
        )
        
        if not search_results["results"]:
            return {
                "question": question,
                "answer": "I couldn't find relevant information in the legal documents to answer your question.",
                "sources": [],
                "confidence": 0.0,
                "model_used": "no_relevant_documents"
            }
        
        # Build context from search results
        context_parts = []
        sources = []
        total_context_length = 0
        
        for i, result in enumerate(search_results["results"]):
            if total_context_length >= max_context_length:
                break
                
            law_title = result.get("law_title", "Unknown Law")
            section_num = result.get("section_number", f"Section {i+1}")
            content = result.get("content", "")
            
            # Format source entry
            source_entry = f"[{law_title}, {section_num}]: {content}"
            
            if total_context_length + len(source_entry) <= max_context_length:
                context_parts.append(source_entry)
                total_context_length += len(source_entry)
                
                sources.append({
                    "law_title": law_title,
                    "section_number": section_num,
                    "content_preview": content[:200] + "..." if len(content) > 200 else content,
                    "relevance_score": result.get("score", 0),
                    "search_type": result.get("search_type", "unknown")
                })
        
        context = "\n\n".join(context_parts)
        
        # Generate answer using LLM
        llm_answer = generate_llm_answer(question, context)
        
        # If detailed mode, add citations
        if detailed:
            citations = "\n\n**Citations:**\n"
            for i, source in enumerate(sources[:5], 1):
                citations += f"{i}. {source['law_title']} (Section {source['section_number']}) - "
                citations += f"Relevance: {source['relevance_score']:.2%}\n"
            
            llm_answer += citations
        
        return {
            "question": question,
            "answer": llm_answer,
            "sources": sources,
            "confidence": search_results["results"][0].get("score", 0.5),
            "context_used": len(context),
            "model_used": "transformers_llm" if qa_pipeline else "rule_based",
            "timestamp": datetime.utcnow().isoformat()
        }
        
    except Exception as e:
        raise HTTPException(500, f"Question answering failed: {str(e)}")

# ============ DOCUMENT SUMMARIZATION ============

@app.get("/api/documents/{doc_id}/summarize")
async def summarize_document(
    doc_id: str,
    max_length: int = Query(200, ge=50, le=500),
    min_length: int = Query(50, ge=20, le=200)
):
    """Summarize a document using LLM"""
    try:
        # Get document
        if db is not None:
            document = laws.find_one({"_id": ObjectId(doc_id)})
            if not document:
                raise HTTPException(404, "Document not found")
            text = document.get("text_preview", document.get("full_text", ""))
            title = document.get("title", "Untitled Document")
        else:
            # File-based retrieval
            laws_file = "data/laws.json"
            if os.path.exists(laws_file):
                with open(laws_file, 'r', encoding='utf-8') as f:
                    all_docs = json.load(f)
                
                document = next((doc for doc in all_docs if doc["id"] == doc_id), None)
                if not document:
                    raise HTTPException(404, "Document not found")
                text = document.get("description", "") + " " + document.get("text_preview", "")
                title = document.get("title", "Untitled Document")
            else:
                raise HTTPException(404, "Document not found")
        
        # Use LLM for summarization if available
        if summarizer and len(text) > 100:
            try:
                summary = summarizer(
                    text,
                    max_length=max_length,
                    min_length=min_length,
                    do_sample=False
                )[0]['summary_text']
                
                return {
                    "document_id": doc_id,
                    "title": title,
                    "summary": summary,
                    "original_length": len(text),
                    "summary_length": len(summary),
                    "compression_ratio": f"{len(summary)/len(text):.1%}",
                    "model_used": "distilbart-cnn"
                }
            except Exception as e:
                logger.warning(f"LLM summarization failed: {e}")
        
        # Fallback: extractive summarization
        sentences = text.split('. ')
        if len(sentences) > 3:
            summary = '. '.join(sentences[:3]) + '.'
        else:
            summary = text[:max_length]
        
        return {
            "document_id": doc_id,
            "title": title,
            "summary": summary,
            "original_length": len(text),
            "summary_length": len(summary),
            "model_used": "extractive_fallback"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Summarization failed: {str(e)}")

# ============ STATISTICS ENDPOINT ============

@app.get("/api/stats")
async def get_statistics():
    """Get system statistics"""
    try:
        if db is not None:
            total_documents = laws.count_documents({})
            total_sections = sections.count_documents({})
            total_queries = queries.count_documents({})
            total_vectors = vectors.count_documents({})
            
            # Get recent documents
            recent_documents = list(laws.find().sort("created_at", DESCENDING).limit(5))
            for doc in recent_documents:
                doc["id"] = str(doc["_id"])
                del doc["_id"]
            
            # Count AI queries (queries with search_type containing 'llm' or 'ai')
            ai_queries = queries.count_documents({
                "search_type": {"$regex": "llm|ai|vector", "$options": "i"}
            })
            
            return {
                "total_documents": total_documents,
                "total_sections": total_sections,
                "total_queries": total_queries,
                "vector_count": total_vectors,
                "ai_queries": ai_queries,
                "recent_documents": recent_documents,
                "timestamp": datetime.utcnow().isoformat()
            }
        else:
            # File-based statistics
            laws_file = "data/laws.json"
            sections_file = "data/sections.json"
            vectors_file = "data/vectors.json"
            queries_file = "data/queries.json"
            
            stats = {
                "total_documents": 0,
                "total_sections": 0,
                "total_queries": 0,
                "vector_count": 0,
                "ai_queries": 0,
                "recent_documents": [],
                "timestamp": datetime.utcnow().isoformat()
            }
            
            if os.path.exists(laws_file):
                with open(laws_file, 'r', encoding='utf-8') as f:
                    laws_data = json.load(f)
                stats["total_documents"] = len(laws_data)
                stats["recent_documents"] = laws_data[-5:] if len(laws_data) > 5 else laws_data
            
            if os.path.exists(sections_file):
                with open(sections_file, 'r', encoding='utf-8') as f:
                    sections_data = json.load(f)
                stats["total_sections"] = len(sections_data)
            
            if os.path.exists(vectors_file):
                with open(vectors_file, 'r', encoding='utf-8') as f:
                    vectors_data = json.load(f)
                stats["vector_count"] = len(vectors_data)
            
            if os.path.exists(queries_file):
                with open(queries_file, 'r', encoding='utf-8') as f:
                    queries_data = json.load(f)
                stats["total_queries"] = len(queries_data)
                
                # Count AI queries
                stats["ai_queries"] = sum(1 for q in queries_data if "llm" in str(q.get("search_type", "")).lower() or 
                                         "ai" in str(q.get("search_type", "")).lower() or 
                                         "vector" in str(q.get("search_type", "")).lower())
            
            return stats
            
    except Exception as e:
        logger.error(f"Error getting statistics: {e}")
        return {
            "total_documents": 0,
            "total_sections": 0,
            "total_queries": 0,
            "vector_count": 0,
            "ai_queries": 0,
            "recent_documents": [],
            "error": str(e)
        }

# ============ BATCH AI ANALYSIS ============

@app.post("/api/ai/analyze")
async def batch_analyze_documents(
    document_ids: List[str] = Form(...),
    analysis_type: str = Form("compare", description="compare, summarize, extract_keywords"),
    questions: Optional[List[str]] = Form(None)
):
    """Batch analyze multiple documents"""
    try:
        results = []
        
        for doc_id in document_ids[:10]:  # Limit to 10 documents
            try:
                # Get document
                if db is not None:
                    document = laws.find_one({"_id": ObjectId(doc_id)})
                    if document:
                        doc_info = {
                            "id": str(document["_id"]),
                            "title": document.get("title"),
                            "category": document.get("category"),
                            "jurisdiction": document.get("jurisdiction"),
                            "year": document.get("year"),
                            "sections_count": document.get("sections_count", 0)
                        }
                        results.append(doc_info)
                else:
                    # File-based retrieval
                    pass
                    
            except Exception as e:
                logger.error(f"Error processing document {doc_id}: {e}")
        
        if analysis_type == "compare" and len(results) > 1:
            # Generate comparison analysis
            comparison = "**Document Comparison Analysis:**\n\n"
            for i, doc in enumerate(results, 1):
                comparison += f"{i}. **{doc['title']}**\n"
                comparison += f"   - Category: {doc.get('category', 'N/A')}\n"
                comparison += f"   - Jurisdiction: {doc.get('jurisdiction', 'N/A')}\n"
                comparison += f"   - Year: {doc.get('year', 'N/A')}\n"
                comparison += f"   - Sections: {doc.get('sections_count', 0)}\n\n"
            
            if summarizer and len(results) > 0:
                try:
                    # Generate insights using LLM
                    insights = "Based on the document metadata, these legal documents cover "
                    insights += f"{len(set(d['category'] for d in results if 'category' in d))} different categories "
                    insights += f"across {len(set(d['jurisdiction'] for d in results if 'jurisdiction' in d))} jurisdictions."
                    comparison += f"**AI Insights:** {insights}\n"
                except:
                    pass
        
        return {
            "analysis_type": analysis_type,
            "documents_analyzed": len(results),
            "results": results,
            "timestamp": datetime.utcnow().isoformat()
        }
        
    except Exception as e:
        raise HTTPException(500, f"Batch analysis failed: {str(e)}")

# ============ AI CHAT ENDPOINT ============

@app.post("/api/ai/chat")
async def chat_with_ai(
    message: str = Form(..., min_length=1),
    conversation_history: Optional[List[Dict]] = Form(None),
    use_documents: bool = Form(True)
):
    """Chat interface with AI about legal matters"""
    try:
        response = {
            "message": "",
            "sources": [],
            "is_legal_advice": False,
            "confidence": 0.0
        }
        
        # Check if message is legal-related
        legal_keywords = ['law', 'legal', 'contract', 'agreement', 'right', 'duty', 
                         'obligation', 'penalty', 'court', 'judge', 'lawyer', 'attorney',
                         'statute', 'regulation', 'clause', 'section', 'article']
        
        is_legal_query = any(keyword in message.lower() for keyword in legal_keywords)
        
        if use_documents and is_legal_query:
            # Use RAG for legal questions
            rag_response = await ask_question(
                question=message,
                detailed=True,
                max_context_length=1500
            )
            
            response["message"] = rag_response["answer"]
            response["sources"] = rag_response["sources"]
            response["confidence"] = rag_response["confidence"]
            
        else:
            # General conversation or non-legal questions
            if tokenizer and model:
                # Use LLM for general response
                try:
                    input_text = f"Conversation:\n{conversation_history[-3:] if conversation_history else ''}\nHuman: {message}\nAI:"
                    inputs = tokenizer(input_text, return_tensors="pt", max_length=512, truncation=True)
                    outputs = model.generate(
                        **inputs,
                        max_length=200,
                        min_length=50,
                        temperature=0.8,
                        do_sample=True
                    )
                    ai_response = tokenizer.decode(outputs[0], skip_special_tokens=True)
                    
                    response["message"] = f"I'm your legal research assistant. {ai_response}"
                    response["confidence"] = 0.7
                    
                except Exception as e:
                    logger.error(f"LLM chat error: {e}")
                    response["message"] = "I'm here to help with legal document research. How can I assist you today?"
            else:
                response["message"] = "I'm your legal research assistant. I can help you search and analyze legal documents. What would you like to know?"
        
        response["timestamp"] = datetime.utcnow().isoformat()
        response["model_used"] = "transformers" if tokenizer else "rule_based"
        
        return response
        
    except Exception as e:
        raise HTTPException(500, f"Chat failed: {str(e)}")

# ============ KEYWORD EXTRACTION ============

@app.get("/api/documents/{doc_id}/keywords")
async def extract_keywords(doc_id: str, top_n: int = Query(10, ge=1, le=50)):
    """Extract key terms from a document"""
    try:
        # Get document text
        if db is not None:
            document = laws.find_one({"_id": ObjectId(doc_id)})
            if not document:
                raise HTTPException(404, "Document not found")
            text = document.get("full_text", document.get("text_preview", ""))
        else:
            # File-based retrieval
            pass
        
        # Simple keyword extraction (could be enhanced with NLP)
        words = re.findall(r'\b[A-Z][a-z]+\b', text)  # Capitalized words
        word_counts = {}
        
        for word in words:
            if len(word) > 3:  # Ignore short words
                word_counts[word] = word_counts.get(word, 0) + 1
        
        # Sort by frequency
        sorted_keywords = sorted(word_counts.items(), key=lambda x: x[1], reverse=True)
        
        # Get top N
        keywords = [{"term": kw, "frequency": freq} for kw, freq in sorted_keywords[:top_n]]
        
        return {
            "document_id": doc_id,
            "keywords": keywords,
            "total_terms_extracted": len(sorted_keywords)
        }
        
    except Exception as e:
        raise HTTPException(500, f"Keyword extraction failed: {str(e)}")

# ============================================
# MAIN ENTRY POINT
# ============================================

if __name__ == "__main__":
    # Install required packages: pip install transformers torch sentence-transformers
    print("\n" + "="*70)
    print("INSTALLATION REQUIREMENTS:")
    print("="*70)
    print("For full LLM functionality, install:")
    print("pip install transformers torch sentence-transformers")
    print("="*70 + "\n")
    
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)