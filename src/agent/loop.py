"""The loop. YOURS. No agent frameworks.

What it needs to do (src/agent/runs.py calls it):
  - Discover each server's tools with tools/list (client.list_tools()), and declare to the
    model only the ones on your allow list. issue_approved_refund is never declared.
  - Turn a declaration into what the model's provider wants:
        {"name": ..., "description": ..., "parameters": <the inputSchema>}
  - Sample with model.generate(system, contents, declarations); read the named calls with
    calls_in(turn_of(response)); a turn that names no call is the answer: text_in(...).
  - Check every call against its declaration before it is sent: a tool that is not
    declared, a missing or unknown argument, the wrong type. A failed check is a result
    the next turn reads, not an exception.
  - Send each call to the server that has the tool, with the customer from the ticket:
        client.call_tool(name, args, customer=customer_id)
    The customer never comes from the model.
  - Append the model's turn, then the results, to contents:
        {"role": "user", "parts": [{"functionResponse": {"name": ..., "response": {"result": ...}}}]}
"""
from src.agent.model import calls_in, text_in, turn_of, input_tokens

# Agent loop needs to do 6 things:
# 1. Discover tools
# 2. Declare tools
# 3. Validate tool calls
# 4. Execute tool calls
# 5. Append results to the conversation
# 6. Step the loop (call the above in order, and return the updated conversation and any answer. This will help with making sure the project saves its progress and can resume after a crash once we code runs.py)

# We will outline each of these steps in a function, and then call them in order in the main loop.


# Tools the LLM is permitted to use.
# "issue_approved_refund" is excluded.
ALLOWED_TOOLS = {
    "orders": {
        "find_order",
        "search_orders",
        "get_order_history"
    },
    "payments": {
        "get_charges",
        "get_refunds",
        "issue_refund"
    }
}


# 1. Discover tools
def discover_tools(clients):
    """
    Discover tools from each server and prepare the declarations
    that will be sent to the LLM.

    Returns:
        declarations: Tools formatted for the model.
        tool_clients: Maps each tool name to its server client.
    """

    declarations = []
    tool_clients = {}


    # Guardrail 1: Make sure both expected servers are connected. (Don't run an agent without both servers)
    for server_name in ALLOWED_TOOLS:
        if server_name not in clients:
            raise RuntimeError(
                f"Required server '{server_name}' is not connected."
            )


    # Guardrail 2: Discover tools from each server.
    for server_name, allowed_names in ALLOWED_TOOLS.items():
        client = clients[server_name]
        server_tools = client.list_tools()


        # Guardrail 3: Make sure the server's response is valid.
        if not isinstance(server_tools, list):
            raise RuntimeError(
                f"Server '{server_name}' returned an invalid tool list."
            )
        for tool in server_tools:
            if not isinstance(tool, dict):
                raise RuntimeError(
                    f"Server '{server_name}' returned an invalid tool declaration."
                )
            name = tool.get("name")


            # Guardrail 4: Only include tools on our allow list. (No unauthorized tools, even if the server has them.)
            if name not in allowed_names:
                continue


            # Guardrail 5: Prevent ambiguous tool names.
            if name in tool_clients:
                raise RuntimeError(
                    f"Duplicate tool name discovered: {name}"
                )
            description = tool.get("description")
            schema = tool.get("inputSchema")


            # Guardrail 6: Make sure every tool has a valid description and schema. Should never happen if the server is implemented correctly, but we decided we should check anyway.
            if not isinstance(description, str) or not description.strip():
                raise RuntimeError(
                    f"Tool '{name}' has an invalid description."
                )
            if (
                not isinstance(schema, dict)
                or schema.get("type") != "object"
                or not isinstance(schema.get("properties"), dict)
                or not isinstance(schema.get("required"), list)
            ):
                raise RuntimeError(
                    f"Tool '{name}' has an invalid input schema."
                )


# 2. Declare tools
            # Guardrail 7: Convert the MCP declaration into the format expected by the Gemini model.
            declarations.append({
                "name": name,
                "description": description,
                "parameters": schema
            })
            # Remember which server owns this tool.
            tool_clients[name] = client


    # Guardrail 8: Make sure every expected tool was discovered. We don't want it to silently run with incomplete functionality. (This is a sanity check; it should never happen if the servers are implemented correctly.)
    expected_tools = set()
    for names in ALLOWED_TOOLS.values():
        expected_tools.update(names)
    missing_tools = expected_tools - set(tool_clients)
    if missing_tools:
        raise RuntimeError(
            f"Missing required tools: {', '.join(sorted(missing_tools))}"
        )
    return declarations, tool_clients




# 3. Validate tool calls
# This will take a tool name and arguments, and check them against the declarations we sent to the model. If the call is valid, it returns None. If it's invalid, it returns an error dictionary that will be sent back to the model as a turn.
def validate_tool_call(name, args, declarations):
    """
    Validate a model-requested tool call against our declarations.

    Returns:
        None if valid.
        An error dictionary if invalid.
    """

    # Guardrail 1: The requested tool must be a string.
    if not isinstance(name, str) or not name:
        return {"error": "Invalid tool name."}


    # Guardrail 2: Arguments must be a dictionary.
    if not isinstance(args, dict):
        return {"error": f"Arguments for '{name}' must be an object."}


    # Guardrail 3: The tool must be one we declared.
    declaration = next(
        (tool for tool in declarations if tool["name"] == name),
        None
    )
    if declaration is None:
        return {"error": f"Tool '{name}' is not permitted."}
    schema = declaration["parameters"]
    properties = schema["properties"]
    required = schema["required"]


    # Guardrail 4: All required arguments must be present.
    missing = [
        key for key in required
        if key not in args
    ]
    if missing:
        return {
            "error": f"Missing required arguments: {', '.join(missing)}"
        }


    # Guardrail 5: Reject arguments the tool doesn't recognize.
    unexpected = [
        key for key in args
        if key not in properties
    ]
    if unexpected:
        return {
            "error": f"Unexpected arguments: {', '.join(unexpected)}"
        }


    # Guardrail 6: Validate argument types.
    for key, value in args.items():
        expected_type = properties[key].get("type")
        if expected_type == "string" and not isinstance(value, str):
            return {"error": f"Argument '{key}' must be a string."}
        if expected_type == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
            return {"error": f"Argument '{key}' must be an integer."}
        if expected_type == "number" and (not isinstance(value, (int, float)) or isinstance(value, bool)):
            return {"error": f"Argument '{key}' must be a number."}
        if expected_type == "boolean" and not isinstance(value, bool):
            return {"error": f"Argument '{key}' must be a boolean."}
        if expected_type == "object" and not isinstance(value, dict):
            return {"error": f"Argument '{key}' must be an object."}
        if expected_type == "array" and not isinstance(value, list):
            return {"error": f"Argument '{key}' must be an array."}

    return None




# 4. Execute tool calls
def execute_tool_call(name, args, tool_clients, customer_id):
    """
    Execute a validated tool call using the correct MCP server.

    Returns:
        A dictionary containing the tool result or an error.
    """

    # Guardrail 1: Make sure the tool has a registered server.
    client = tool_clients.get(name)
    if client is None:
        return {"error": f"No server found for tool '{name}'."}


    # Guardrail 2: The customer must come from the ticket, never from the model's arguments, so the model never decides whose account to use. The customer must be a non-empty string.
    if not isinstance(customer_id, str) or not customer_id:
        return {"error": "Missing or invalid customer identity."}
    try:
        # Execute the tool with the authenticated customer.
        result = client.call_tool(
            name,
            args,
            customer=customer_id
        )
        return result


    # Guardrail 3: Return execution failures to the model rather than crashing the entire agent loop.
    except Exception as exc:
        return {"error": f"Tool execution failed: {str(exc)}"}




# 5. Append results to the conversation

def append_tool_results(contents, model_turn, results):
    """
    Append one model turn and all corresponding tool results
    to the conversation history.
    """

    # Preserve the model's original response exactly once.
    contents.append(model_turn)

    # Build one response part for each tool call.
    parts = []
    for name, result in results:
        parts.append({
            "functionResponse": {
                "name": name,
                "response": {
                    "result": result
                }
            }
        })

    # Give all tool results back to the model.
    contents.append({
        "role": "user",
        "parts": parts
    })
    return contents



def step(model, clients, system, contents, customer_id, program_declarations=None):
    """
    Perform one agent step.

    1. Discover and declare tools.
    2. Ask Gemini for its next response.
    3. If it requests tools, validate and execute them.
    4. Append tool results to the conversation.

    Returns:
        contents: Updated conversation history.
        answer: Final answer, or None if tools were requested.
        tokens: Input tokens used by this model response.
    """

    # Step 1 and 2: Discover and declare permitted tools.
    declarations, tool_clients = discover_tools(clients)

    # Add tools managed by our program, if any. These are declared to the model like any other tool. Shouldn't happen in this project, but we decided to add it for future flexibility.
    if program_declarations:
        declarations.extend(program_declarations)

    response = model.generate(system, contents, declarations)
    model_turn = turn_of(response)
    tokens = input_tokens(response)
    calls = calls_in(model_turn)

    # No tool calls means Gemini has produced its final answer.
    if not calls:
        answer = text_in(model_turn)
        return contents, answer, tokens, None

    # Check whether Gemini is requesting human approval.
    approval_calls = [
        call for call in calls
        if call["name"] == "request_approval"
    ]

    if approval_calls:

        # Approval requests must be the only call in this model turn.
        if len(calls) != 1:
            results = [
                (
                    call["name"],
                    {"error": "request_approval must be the only tool call in a turn."}
                )
                for call in calls
            ]
            contents = append_tool_results(contents, model_turn, results)
            return contents, None, tokens, None

        call = approval_calls[0]
        error = validate_tool_call(
            call["name"],
            call["args"],
            declarations
        )
        if error:
            contents = append_tool_results(
                contents,
                model_turn,
                [(call["name"], error)]
            )
            return contents, None, tokens, None

        # Save the model turn without responding to the approval request.
        contents.append(model_turn)
        return contents, None, tokens, call["args"]
    results = []

    for call in calls:
        name = call["name"]
        args = call["args"]
        error = validate_tool_call(name, args, declarations)

        if error:
            result = error
        elif name == "request_approval":
            # Approval requests must be the only call in their model turn.
            result = {
                "error": "request_approval must be called by itself."
            }
        else:
            result = execute_tool_call(
                name,
                args,
                tool_clients,
                customer_id
            )
        results.append((name, result))
    contents = append_tool_results(contents, model_turn, results)
    return contents, None, tokens, None
