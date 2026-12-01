"""Encode a single committed conversation for off-line reading or processing."""
import json


def write_transcript(output, session, messages, file_format):
    def put(text):
        output.write(text.encode("utf-8"))

    if file_format == "json":
        put('{"schema_version":1,"session":')
        put(json.dumps(session, ensure_ascii=False))
        put(',"messages":[')
        for index, message in enumerate(messages):
            if index:
                put(",")
            put("\n" + json.dumps(message, ensure_ascii=False))
        put("]}\n")
    elif file_format == "txt":
        put(f"{session['title'] or '未命名会话'}\n\n会话 ID  {session['id']}\n"
            f"模型  {session['tier'].upper()}\n项目  {session['project'] or '（无）'}\n"
            f"创建时间  {session['created_at']}\n更新时间  {session['updated_at']}\n")
        for message in messages:
            who = "用户" if message["role"] == "user" else "助手"
            if message.get("origin_tier"):
                who += " · " + message["origin_tier"].upper()
            if message.get("finish_reason") == "length":
                who += " · 达到输出上限"
            context = message.get("history_context")
            if context and context["included_turns"] < context["total_turns"]:
                who += f" · 带入历史 {context['included_turns']}/{context['total_turns']} 轮"
            put(f"\n[{who} · {message['created_at']}]\n{message['content']}\n")
    else:
        raise ValueError("未知导出格式")
