
import os
from google.adk.runners import Runner
#persistence
from google.adk.sessions import DatabaseSessionService
from .agent import root_agent
from google.genai import types



##### AGENT CALL FUNCTIONS #####

async def process_agent_response(event):
    if event.is_final_response():
        if event.content and event.content.parts:
            return event.content.parts[0].text
    return None

async def call_agent_async(runner, user_id, session_id, query):
    #message sent to agent
    content = types.Content(role="user", parts=[types.Part(text=query)])
    final_response_text = None

    try:
        async for event in runner.run_async(user_id=user_id, session_id=session_id, new_message=content):
            response = await process_agent_response(event)

            if response:
                final_response_text = response
        return final_response_text
    
    except Exception as e:
        print(f"Agent Error: {e}")
        #re-raise so run_agent_celery can retry transient LLM errors
        raise



##### IMPLEMENT PERSISTENCE ######

#creates a new session with fresh event history
async def manual_create(session_service, app_name, user_id, state):
            new_session = await session_service.create_session(
                app_name = app_name,
                user_id = user_id,
                state = state,
            )
            return new_session.id


async def run_agent(query, event_id="DEFAULT"):
    app_name = "TOUR_SCHEDULER"
    user_id = event_id

    db_url = os.environ.get("DATABASE_URL")

    # DatabaseSessionService requires async driver
    if db_url and db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    #every call runs in its own asyncio.run() event loop, so the engine and its
    #connection pool can't be shared between calls; close them when done
    session_service = DatabaseSessionService(db_url=db_url)
    try:
        initial_state = {
        "problem_id": "Rhett",
        }

        existing_sessions = await session_service.list_sessions(
            app_name = app_name,
            user_id = user_id,
        )

        #find_existing/create_new session
        if existing_sessions and len(existing_sessions.sessions) > 0:
            session_id = existing_sessions.sessions[0].id
            session = await session_service.get_session(app_name=app_name, user_id=user_id, session_id=session_id)

            #Clear conversation history
            if len(session.events) > 50:
                print(f"Event limit reached (50), deleting session {session_id}")
                await session_service.delete_session(app_name=app_name, user_id=user_id, session_id=session_id)
                session_id = await manual_create(session_service, app_name, user_id, initial_state)

            print(f"Continuing existing session {session_id}")

        else:
            session_id = await manual_create(session_service, app_name, user_id, initial_state)


        #runner
        runner = Runner(
            agent = root_agent,
            app_name = app_name,
            session_service = session_service
        )

        #call agent with runner + session + query
        return await call_agent_async(runner, user_id, session_id, query)
    finally:
        await session_service.close()