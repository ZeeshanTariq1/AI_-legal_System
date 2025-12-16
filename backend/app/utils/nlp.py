import hashlib
import math
import re
import logging
import pypdf
from typing import List, Dict, Any
from fastapi import HTTPException
import torch
from transformers import pipeline, AutoTokenizer, AutoModelForSeq2SeqLM

# Global Model Variables
qa_pipeline = None
summarizer = None
tokenizer = None
model = None

logger = logging.getLogger(__name__)

def initialize_llm_models():
    """Initialize LLM models for Q&A and summarization"""
    global qa_pipeline, summarizer, tokenizer, model
    try:
        logger.info("Initializing LLM models...")
        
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
        
        # For general text generation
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

def create_vector_embedding(text: str, vector_size: int = 384) -> List[float]:
    """Create vector embedding using sentence-transformers"""
    try:
        from sentence_transformers import SentenceTransformer
        # Load model (cached after first load)
        if not hasattr(create_vector_embedding, "model"):
            logger.info("Loading sentence transformer model...")
            create_vector_embedding.model = SentenceTransformer('all-MiniLM-L6-v2')
        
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
        return [0.0] * vector_size

def cosine_similarity(vec1: List[float], vec2: List[float]) -> float:
    if len(vec1) != len(vec2):
        return 0.0
    dot_product = sum(a * b for a, b in zip(vec1, vec2))
    norm1 = math.sqrt(sum(a * a for a in vec1))
    norm2 = math.sqrt(sum(b * b for b in vec2))
    if norm1 == 0 or norm2 == 0:
        return 0.0
    return dot_product / (norm1 * norm2)

def extract_text_from_pdf(file_path: str) -> str:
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
    sections = []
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
            if current_section is not None and current_content:
                sections.append({
                    'section_number': current_section,
                    'title': current_title[:200] if current_title else f"Section {current_section}",
                    'content': ' '.join(current_content),
                })
            
            current_section = section_number
            current_content = [line]
            title_part = re.sub(r'(?i)^\s*(section|article|§|clause|rule)\s+(\d+[A-Z]*)\s*', '', line)
            title_part = re.sub(r'^(\d+[A-Z]*)\.\s*', '', title_part)
            current_title = title_part.strip()
        elif current_section is not None:
            current_content.append(line)

    if current_section is not None and current_content:
        sections.append({
            'section_number': current_section,
            'title': current_title[:200] if current_title else f"Section {current_section}",
            'content': ' '.join(current_content),
        })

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

def generate_rule_based_answer(question: str, context: str) -> str:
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
AI Legal Analysis
Question: {question}
Answer: {answer}
Context Used: The response is based on analysis of relevant legal document sections.
Method: Rule-based inference from document patterns
Disclaimer: This is an automated analysis. For legal advice, consult a qualified attorney.
"""

def generate_llm_answer(question: str, context: str) -> str:
    try:
        if qa_pipeline is not None:
            try:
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
                    
                    formatted_answer = f"""
AI Legal Analysis
Question: {question}
Answer: {answer}
Confidence Score: {score:.2%}
Source Context: Based on the provided legal document sections.
Disclaimer: This AI-generated analysis is for informational purposes only and should not be considered legal advice. Always consult with a qualified legal professional for specific legal matters.
"""
                    return formatted_answer
            except Exception as e:
                logger.warning(f"QA pipeline error: {e}")

        if summarizer is not None and len(context) > 100:
            try:
                summary = summarizer(
                    context,
                    max_length=150,
                    min_length=50,
                    do_sample=False
                )[0]['summary_text']
                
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
AI Legal Analysis
Question: {question}
Answer: {answer}
Analysis Method: Document summarization and inference
Disclaimer: This AI-generated analysis is for informational purposes only. Consult a legal professional for advice.
"""
            except Exception as e:
                logger.warning(f"Summarization error: {e}")

        return generate_rule_based_answer(question, context)
        
    except Exception as e:
        logger.error(f"Error in generate_llm_answer: {e}")
        return generate_rule_based_answer(question, context)