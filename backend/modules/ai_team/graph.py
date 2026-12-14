import os


from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, MessagesState, StateGraph


from modules.ai_team.tools import list_files, read_file, web_search, write_file


MAX_DEVELOPER_PASSES = 3


# ponytail: both speak the OpenAI API, so one ChatOpenAI class covers both
LLMS = {
    "ollama": dict(
        base_url="http://localhost:11434/v1",
        api_key="ollama",
        model=os.getenv("OLLAMA_MODEL", "qwen3:4b")),
    "groq": dict(
        base_url="https://api.groq.com/openai/v1",
        api_key=os.getenv("GROQ_API_KEY"),
        model=os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")),
}


def create_chat_model(llm="groq"):
    # max_retries: free tiers hit tokens-per-minute limits; this waits them out
    return ChatOpenAI(
        **LLMS[llm],
        temperature=0,
        max_retries=6
    )


def last_answer(messages, name):
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (message.type == "ai" and message.name == name
                and message.content and not message.tool_calls):
            return index, message.content
    return -1, ""


def build_team(model=None, docs_tools=()):
    model = model or create_chat_model()
    planner_tools = [list_files, read_file, *docs_tools] + \
        ([web_search] if os.getenv("TAVILY_API_KEY") else [])
    # MCP tool names don't say "Context7", so the prompts have to
    docs_names = ", ".join(t.name for t in docs_tools)
    docs_hint = (f" Your Context7 documentation tools are: {docs_names}. "
                 "Use them for library docs.") if docs_tools else ""

    planner = create_agent(
        model,
        planner_tools,
        name="planner",
        system_prompt=("You are a Python planner. Read the request and any existing files. "
                       "Reply with short requirements, implementation steps and numbered "
                       "acceptance criteria. If you search the web, list source URLs. "
                       "Do not write code." + docs_hint),
    )

    developer = create_agent(
        model,
        [list_files, read_file, write_file, *docs_tools],
        name="developer",
        system_prompt=("You are a Python developer. Implement the plan by saving complete files "
                       "with write_file. Every call must include both a relative path and the "
                       "complete content string. Before writing, decide the complete contents of every "
                       "file you need to change. Call write_file exactly once per file; never "
                       "rewrite a file or read it back just to verify your own write. Keep files "
                       "small (split large modules). After all writes, give a short summary and "
                       "let the reviewer inspect the result. If the reviewer gave feedback, fix "
                       "every point, again with at most one write per changed file. "
                       "Reply with the files you changed. Never claim you ran the code." + docs_hint),
    )

    reviewer = create_agent(
        model, [list_files, read_file], name="reviewer",
        system_prompt=("You are a code reviewer. Read every file and check it against the "
                       "acceptance criteria and edge cases. Start your reply with exactly "
                       "APPROVED or CHANGES REQUESTED, then list specific fixes. "
                       "You cannot run code: never claim tests passed."),
    )

    # The workflow order is fixed, so route it in LangGraph instead of asking
    # the model to call handoff tools. This avoids provider-generated, invalid
    # handoff names stopping the entire run.
    graph = StateGraph(MessagesState)

    def run_agent(agent, name):
        async def invoke(state: MessagesState, config: RunnableConfig):
            request = next(
                (message for message in reversed(state["messages"])
                 if message.type == "human"),
                None,
            )
            if request is None:
                raise ValueError("The team needs a user request to start.")

            # Each worker gets only the current task and the previous workers'
            # short reports. Tool transcripts and older project chat stay out
            # of later model calls; files remain available through the tools.
            messages = [HumanMessage(content=request.content)]
            if name != "planner":
                _, plan = last_answer(state["messages"], "planner")
                if plan:
                    messages.append(AIMessage(name="planner", content=plan))
            if name == "developer":
                _, feedback = last_answer(state["messages"], "reviewer")
                if feedback:
                    messages.append(AIMessage(name="reviewer", content=feedback))
            elif name == "reviewer":
                _, implementation = last_answer(state["messages"], "developer")
                if implementation:
                    messages.append(AIMessage(name="developer", content=implementation))

            result = await agent.ainvoke({"messages": messages}, config)
            replies = [
                message for message in result["messages"][len(messages):]
                if isinstance(message, AIMessage) and not message.tool_calls
            ]
            if not replies:
                raise RuntimeError(f"The {name} agent did not return a final reply.")
            reply = replies[-1]
            if not reply.name:
                reply = reply.model_copy(update={"name": name})
            return {"messages": [reply]}
        return invoke

    graph.add_node("planner", run_agent(planner, "planner"))
    graph.add_node("developer", run_agent(developer, "developer"))
    graph.add_node("reviewer", run_agent(reviewer, "reviewer"))

    def after_review(state):
        review_at, review = last_answer(state["messages"], "reviewer")
        developer_at, _ = last_answer(state["messages"], "developer")
        attempts = sum(
            1 for message in state["messages"]
            if message.type == "ai" and message.name == "developer"
            and message.content and not message.tool_calls
        )
        approved = (review_at > developer_at
                    and review.lstrip("*#_ ").upper().startswith("APPROVED"))
        return "finish" if approved or attempts >= MAX_DEVELOPER_PASSES else "developer"

    def finish(state, config: RunnableConfig):
        review_at, review = last_answer(state["messages"], "reviewer")
        developer_at, _ = last_answer(state["messages"], "developer")
        approved = (review_at > developer_at
                    and review.lstrip("*#_ ").upper().startswith("APPROVED"))
        files = sorted(config["configurable"]["files"])
        lines = ["APPROVED" if approved else "DRAFT"]
        if files:
            lines.append("Files: " + ", ".join(files))
        if not approved and review:
            lines.append("Open reviewer feedback: " + review)
        return {"messages": [AIMessage(content="\n".join(lines))]}

    graph.add_node("finish", finish)
    graph.add_edge(START, "planner")
    graph.add_edge("planner", "developer")
    graph.add_edge("developer", "reviewer")
    graph.add_conditional_edges("reviewer", after_review)
    graph.add_edge("finish", END)
    return graph.compile()


if __name__ == "__main__":
    # show students the team graph
    print(build_team().get_graph().draw_mermaid())
