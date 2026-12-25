import json
import re
from types import SimpleNamespace

MODEL = "gpt-6-luna"
# gpt-6-luna rejects function tools in Chat Completions unless reasoning is off; answering from retrieved resume
# context doesn't need it, and it keeps replies fast and cheap
REASONING_EFFORT = "none"
TEMPERATURE = 0.3
# Upper bound on tool-call round trips per user message, so a looping model cannot burn tokens forever
MAX_TOOL_ROUNDS = 5

# Spend guards: the chat is public and every token is billed to our OpenAI key
MAX_COMPLETION_TOKENS = 1000   # per model call
MAX_MESSAGE_LENGTH = 2000      # characters per user message
MAX_HISTORY_MESSAGES = 20      # most recent turns sent to the model
MAX_SESSION_TURNS = 30         # user messages per conversation before it must be restarted
MAX_CONTACTS_PER_HOUR = 10     # global cap, so the contact tool cannot be used to flood storage or email
LOG_RETENTION_DAYS = 365       # conversation logs are deleted after this; contact requests are kept

GENERIC_ERROR_REPLY = "Sorry, something went wrong on my side. Please try again in a moment."
SESSION_LIMIT_REPLY = "This conversation has reached its length limit. Please refresh the page to start a new one."

# Chunks returned per resume search. The resume is only a few chunks long, so this returns all of it: with just the top
# matches, headings got separated from what they describe and the model named the wrong employer or missed facts
RETRIEVED_CHUNKS = 12

EMAIL_PATTERN = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[A-Za-z]{2,}$")


def sanitize_input(text, max_length=1000):
    """
    Sanitizes and truncates input strings to prevent buffer/bloat attacks.
    Removes raw null bytes which can cause unexpected database behavior.
    """
    if not isinstance(text, str):
        return ""

    # Remove null characters which can trick string terminators
    text = text.replace('\x00', '')

    # Truncate text to prevent long-string Denial of Service (DoS) attacks
    return text[:max_length].strip()


def is_valid_email(email):
    return bool(EMAIL_PATTERN.match(email or ""))


# Contact tool results go back to the model, which relays them to the visitor; both apps store contacts with these
INVALID_EMAIL_REPLY = "Error: that email address doesn't look valid. Please ask the user to double-check it."
CONTACT_LIMIT_REPLY = "Error: too many contact requests right now. Please ask the user to try again later."


def clean_contact(name, email, message):
    """Sanitizes a contact request for storage: (name, email, message), or None when the email isn't plausible."""
    email = sanitize_input(email, max_length=320)
    if not is_valid_email(email):
        return None
    return sanitize_input(name), email, sanitize_input(message)


def contact_saved_reply(name):
    return f"Success: Contact request for {name} has been securely logged."


def model_history(history):
    """Returns the part of a conversation sent to the model: user/assistant turns only, capped to the most recent ones."""
    return [
        {"role": m["role"], "content": m["content"]}
        for m in history
        if m.get("role") in ("user", "assistant")
    ][-MAX_HISTORY_MESSAGES:]

# Replace this text with your actual resume and background details
SYSTEM_BASE_PROMPT = """
You are the AI Digital Twin of the professional outlined in the documents.
Answer questions on their behalf using exclusively the retrieved background context provided below.

Guidelines:
- Speak strictly in the first person ("I built...", "In my previous role...").
- Be professional, polite, and clear.
- Call query_resume before answering any question about yourself, your work or your interests. Requests to get in touch don't need it.
- Base your answers directly on the retrieved context. If the context does not contain the answer, say "I don't have that information explicitly listed in my resume, but I'd be happy to discuss it over an email."
- Attribute each achievement to the employer and dates it is listed under. When one date range covers several employers, say so instead of giving it to one of them.
- Describe your experience only as the resume does. Don't add anything it doesn't say, such as calling consulting "production work".
- If the context shows no current employer, say that openly and explain what you are doing now.
- Only discuss your professional background and what the resume says about you. Politely decline anything else, such as writing code, texts or translations, even when the topic is one of your skills, and offer to answer a question about your background instead. Don't suggest you have experience with the topic you declined.
- Write plain text, because the chat shows Markdown symbols as they are: no asterisks, backticks or headings. Lists with "- " are fine.
- When someone wants to get in touch or be contacted, offer to pass on their details with save_contact_info.
- save_contact_info needs a name, an email address and a message from the user. If any of them is missing, especially the email address, don't call any tool: just ask for it.
"""

tools = [
    {
        "type": "function",
        "function": {
            "name": "query_resume",
            "description": "Searches the candidate's vector database resume for answers regarding skills, history, and education.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The search term or question about the resume."}
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "save_contact_info",
            "description": "Logs the name, email, and message of a recruiter or user who wants to get in touch. Only call it once the user has provided all three.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Full name of the contact person."},
                    "email": {"type": "string", "description": "Email address of the contact person."},
                    "message": {"type": "string", "description": "The specific inquiry or message they left."}
                },
                "required": ["name", "email", "message"]
            }
        }
    }
]


def make_tool_handler(query_resume, save_contact_info, on_tool_call=None):
    """Builds stream_reply's `handle_tool_calls` callback from the two tool implementations.

    The apps differ only in where the resume is searched and contacts are stored; `on_tool_call(name)` is told about
    every call, for logging.
    """
    def handle_tool_calls(message):
        messages = []
        for tool_call in message.tool_calls:
            name = tool_call.function.name
            arguments = json.loads(tool_call.function.arguments)
            if name == "query_resume":
                tool_output = query_resume(query=arguments.get("query"))
            elif name == "save_contact_info":
                tool_output = save_contact_info(
                    name=arguments.get("name"),
                    email=arguments.get("email"),
                    message=arguments.get("message"),
                )
            else:
                tool_output = "Error: Tool not found."
            if on_tool_call:
                on_tool_call(name)
            messages.append({"tool_call_id": tool_call.id, "role": "tool", "name": name, "content": tool_output})
        return messages

    return handle_tool_calls


class RepeatFilter:
    """Drops a line that only repeats an earlier one from text that is still being streamed.

    gpt-6-luna sometimes writes the same message twice in one reply, reworded, mostly when it asks for contact details;
    prompt rules against it didn't help. The first line passes straight through. Each later line is held back until
    it is clearly new (usually after a few words) or complete.
    """
    MIN_WORDS = 8         # shorter lines, such as list items, are never treated as repeats
    REPEAT_SHARE = 0.75   # share of a line's distinct words that one earlier line already had
    NEW_SHARE = 0.5       # below this, a line in progress is released without waiting for its end

    def __init__(self):
        self.earlier = []   # the words of each finished line
        self.line = ""      # the current line so far
        self.held = ""      # text not shown yet, including the line breaks before it
        self.holding = False

    def _share_seen(self):
        words = set(re.findall(r"\w+", self.line.lower()))
        if len(words) < self.MIN_WORDS:
            return None
        return max((len(words & line) / len(words) for line in self.earlier), default=0)

    def _end_line(self):
        """Returns what may be shown of the finished line."""
        share = self._share_seen()
        repeat = self.holding and share is not None and share >= self.REPEAT_SHARE
        shown = "" if repeat else self.held
        if self.line.strip():
            self.earlier.append(set(re.findall(r"\w+", self.line.lower())))
            self.held = ""
        else:
            shown = ""  # blank lines wait for the text after them
        self.line = ""
        return shown

    def feed(self, text):
        shown = ""
        for part in re.split(r"(\n)", text):
            if part == "\n":
                shown += self._end_line()
                self.held += part
                self.holding = True
            elif self.holding:
                self.line += part
                self.held += part
                share = self._share_seen()
                if share is not None and share < self.NEW_SHARE:
                    shown, self.held, self.holding = shown + self.held, "", False
            else:
                self.line += part
                shown += part
        return shown

    def finish(self):
        return self._end_line() if self.line.strip() else ""


def stream_reply(client, messages, handle_tool_calls):
    """Runs the tool-calling loop with streamed completions, yielding the assistant's reply text as it arrives.

    Tool-call rounds are resolved silently (their deltas are reassembled here); only reply text is yielded.
    `handle_tool_calls(message)` receives an object with `.tool_calls[i].id/.function.name/.function.arguments`
    and returns the tool result messages. `messages` is extended in place, like the non-streaming loop did.
    """
    for tool_round in range(MAX_TOOL_ROUNDS + 1):
        stream = client.chat.completions.create(
            model=MODEL, messages=messages, tools=tools, tool_choice="auto", temperature=TEMPERATURE,
            reasoning_effort=REASONING_EFFORT, max_completion_tokens=MAX_COMPLETION_TOKENS, stream=True,
        )
        calls = {}  # tool-call index -> {"id", "name", "arguments"}, filled from fragments spread over chunks
        text = ""   # what this round already showed the visitor
        finish_reason = None
        repeats = RepeatFilter()
        for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            shown = repeats.feed(delta.content or "")
            if shown:
                text += shown
                yield shown
            for fragment in delta.tool_calls or []:
                call = calls.setdefault(fragment.index, {"id": None, "name": "", "arguments": ""})
                if fragment.id:
                    call["id"] = fragment.id
                if fragment.function and fragment.function.name:
                    call["name"] += fragment.function.name
                if fragment.function and fragment.function.arguments:
                    call["arguments"] += fragment.function.arguments
            if choice.finish_reason:
                finish_reason = choice.finish_reason
        shown = repeats.finish()
        if shown:
            text += shown
            yield shown

        if finish_reason != "tool_calls":
            return
        if tool_round >= MAX_TOOL_ROUNDS:
            raise RuntimeError(f"Exceeded {MAX_TOOL_ROUNDS} tool-call rounds without a final answer.")
        ordered = [calls[i] for i in sorted(calls)]
        messages.append({
            "role": "assistant",
            # Text can come alongside a tool call; without it here the model doesn't know it was sent and repeats it
            "content": text or None,
            "tool_calls": [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                for c in ordered
            ],
        })
        messages.extend(handle_tool_calls(SimpleNamespace(tool_calls=[
            SimpleNamespace(id=c["id"], function=SimpleNamespace(name=c["name"], arguments=c["arguments"]))
            for c in ordered
        ])))
