"""
FastAPI AI Microservice for ResolveAI
Fully async 5-agent RAG pipeline: Retrieve → Gate → Triage → Resolve → Compliance
Powered by Groq API (fast LPU inference) + Google Gemini embeddings
"""

from fastapi import FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import os
import sys
from pathlib import Path
from typing import Optional, List
import logging

# Add src to path for imports
sys.path.insert(0, str(Path(__file__).parent))

from src.models import TicketInput, OrderContext, OrderItem, CustomerTier
from src.orchestrator_langgraph import SupportOrchestrator
from src.monitoring import CircuitBreakerMetrics

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize FastAPI app
app = FastAPI(
    title="ResolveAI API",
    description="AI-powered customer support ticket resolution microservice",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# CORS configuration - Allow requests from frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",  # React dev
        "http://localhost:5173",  # Vite dev
        "https://*.vercel.app",   # Vercel deployments
        os.getenv("FRONTEND_URL", "*")  # Production frontend
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Global orchestrator instance
orchestrator: Optional[SupportOrchestrator] = None
metrics_tracker: Optional[CircuitBreakerMetrics] = None


# Request/Response Models for API
class OrderItemRequest(BaseModel):
    """Order item in API request"""
    name: str
    sku: Optional[str] = ""
    category: Optional[str] = ""
    price: float
    quantity: int = 1


class OrderContextRequest(BaseModel):
    """Order context in API request"""
    order_id: str
    order_date: str
    delivery_date: Optional[str] = None
    estimated_delivery: Optional[str] = None
    items: List[OrderItemRequest] = []
    total_amount: float
    payment_method: str = "credit_card"
    shipping_method: str = "standard"
    shipping_address_country: str = "US"
    shipping_address_state: Optional[str] = None
    seller_type: str = "direct"
    seller_name: Optional[str] = None


class TicketRequest(BaseModel):
    """API request model for ticket resolution"""
    ticket_id: str
    customer_name: str
    customer_email: str
    customer_tier: str = "bronze"
    ticket_text: str
    order_context: Optional[OrderContextRequest] = None


class TicketResponse(BaseModel):
    """API response model for resolved ticket"""
    ticket_id: str
    issue_type: str
    priority: str
    customer_response: str
    internal_notes: str
    actions_to_take: List[str]
    citations: List[str]
    compliance_status: str
    requires_escalation: bool
    escalation_reason: str
    rewrite_count: int
    processing_time_ms: Optional[float] = None


class HealthResponse(BaseModel):
    """Health check response"""
    status: str
    service: str
    version: str
    faiss_initialized: bool


# Startup event
@app.on_event("startup")
async def startup_event():
    """Initialize the AI orchestrator on startup"""
    global orchestrator, metrics_tracker
    try:
        import time
        start_time = time.time()
        
        logger.info("=" * 60)
        logger.info("ResolveAI AI Service Starting...")
        logger.info("=" * 60)
        logger.info(f"Environment: {os.getenv('RENDER', 'local')}")
        logger.info(f"GROQ_MODEL: {os.getenv('GROQ_MODEL', 'not set')}")
        logger.info(f"EMBEDDING_MODEL: {os.getenv('EMBEDDING_MODEL', 'not set')}")
        logger.info(f"VECTOR_STORE_PATH: {os.getenv('VECTOR_STORE_PATH', 'not set')}")
        
        logger.info("\nInitializing orchestrator...")
        orchestrator = SupportOrchestrator()
        metrics_tracker = CircuitBreakerMetrics()
        
        startup_time = time.time() - start_time
        logger.info(f"✓ Orchestrator initialized in {startup_time:.2f}s")
        logger.info("=" * 60)
        logger.info("Service Ready!")
        logger.info("=" * 60)
        
    except Exception as e:
        logger.error("=" * 60)
        logger.error("STARTUP FAILED!")
        logger.error("=" * 60)
        logger.error(f"Error: {str(e)}")
        logger.error("Stack trace:", exc_info=True)
        
        # Don't raise - let health endpoint report the error
        # This allows Render to keep the service running
        logger.error("Service will run in degraded mode - check /health endpoint")
        logger.error("=" * 60)


# Health check endpoint
@app.get("/", response_model=HealthResponse)
@app.get("/health", response_model=HealthResponse)
async def health_check():
    """Health check endpoint for monitoring"""
    is_initialized = orchestrator is not None
    
    # Log health check for debugging (but not too verbose)
    if not is_initialized:
        logger.warning("Health check: Service NOT initialized")
    
    return HealthResponse(
        status="healthy" if is_initialized else "unhealthy",
        service="ResolveAI AI Service",
        version="1.0.0",
        faiss_initialized=is_initialized
    )


# Main ticket resolution endpoint
@app.post("/api/resolve-ticket", response_model=TicketResponse)
async def resolve_ticket(ticket_request: TicketRequest):
    """
    Resolve a customer support ticket through the 5-agent async pipeline:
      1. Retrieve  — FAISS semantic search with Gemini embeddings
      2. Gate      — circuit breaker (similarity threshold)
      3. Triage    — LLM classifies issue type & priority
      4. Resolution— LLM generates grounded, cited response
      5. Compliance— LLM audits response; rewrites once if non-compliant
    """
    if not orchestrator:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI service is still initializing. Please try again in a moment."
        )
    
    try:
        import time
        start_time = time.time()
        
        # Convert API request to internal model
        order_ctx = None
        if ticket_request.order_context:
            order_ctx = OrderContext(
                order_id=ticket_request.order_context.order_id,
                order_date=ticket_request.order_context.order_date,
                delivery_date=ticket_request.order_context.delivery_date,
                estimated_delivery=ticket_request.order_context.estimated_delivery,
                items=[
                    OrderItem(
                        name=item.name,
                        sku=item.sku,
                        category=item.category,
                        price=item.price,
                        quantity=item.quantity
                    )
                    for item in ticket_request.order_context.items
                ],
                total_amount=ticket_request.order_context.total_amount,
                payment_method=ticket_request.order_context.payment_method,
                shipping_method=ticket_request.order_context.shipping_method,
                shipping_address_country=ticket_request.order_context.shipping_address_country,
                shipping_address_state=ticket_request.order_context.shipping_address_state,
                seller_type=ticket_request.order_context.seller_type,
                seller_name=ticket_request.order_context.seller_name
            )
        
        # Map customer tier string to enum
        tier_map = {
            "bronze": CustomerTier.BRONZE,
            "silver": CustomerTier.SILVER,
            "gold": CustomerTier.GOLD,
            "platinum": CustomerTier.PLATINUM
        }
        customer_tier = tier_map.get(ticket_request.customer_tier.lower(), CustomerTier.BRONZE)
        
        ticket_input = TicketInput(
            ticket_id=ticket_request.ticket_id,
            customer_name=ticket_request.customer_name,
            customer_email=ticket_request.customer_email,
            customer_tier=customer_tier,
            ticket_text=ticket_request.ticket_text,
            order_context=order_ctx
        )
        
        # Process ticket through async AI pipeline
        logger.info(f"Processing ticket {ticket_request.ticket_id}")
        result = await orchestrator.resolve_ticket(ticket_input)
        
        processing_time_ms = (time.time() - start_time) * 1000
        logger.info(f"✓ Ticket {ticket_request.ticket_id} resolved in {processing_time_ms:.0f}ms")
        
        # top_similarity comes from the pipeline result — no second FAISS call needed
        from src.orchestrator_langgraph import SIMILARITY_THRESHOLD
        top_similarity = result.top_similarity
        
        if metrics_tracker:
            metrics_tracker.record_ticket(
                ticket_id=ticket_request.ticket_id,
                query=ticket_request.ticket_text,
                top_similarity=top_similarity,
                threshold=SIMILARITY_THRESHOLD,
                action="escalated" if result.requires_escalation else "resolved",
                latency_ms=processing_time_ms,
                token_usage=None
            )
        
        # Convert to API response
        return TicketResponse(
            ticket_id=result.ticket_id,
            issue_type=result.issue_type,
            priority=result.priority,
            customer_response=result.customer_response,
            internal_notes=result.internal_notes,
            actions_to_take=result.actions_to_take,
            citations=result.citations,
            compliance_status=result.compliance_status,
            requires_escalation=result.requires_escalation,
            escalation_reason=result.escalation_reason,
            rewrite_count=result.rewrite_count,
            processing_time_ms=processing_time_ms
        )
        
    except Exception as e:
        logger.error(f"Error processing ticket {ticket_request.ticket_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to process ticket: {str(e)}"
        )


# Policy search endpoint (optional, for debugging/testing)
@app.post("/api/search-policies")
async def search_policies_endpoint(query: str, k: int = 3):
    """Search policy documents directly (for debugging)"""
    if not orchestrator:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI service is still initializing"
        )
    
    try:
        from src.orchestrator_langgraph import search_policies
        results = await search_policies(query, k)
        return {"query": query, "results": results}
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


# Metrics endpoint (for monitoring circuit breaker performance)
@app.get("/api/metrics")
async def get_metrics():
    """Get circuit breaker performance metrics"""
    if not metrics_tracker:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Metrics tracker not initialized"
        )
    
    try:
        summary = metrics_tracker.get_summary()
        return summary
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        reload=True,
        log_level="info"
    )
