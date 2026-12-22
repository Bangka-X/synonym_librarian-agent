"""Messaging facts: topics/queues/streams a repo publishes to or subscribes to, regex based.
Systems: kafka (producer.send/produce, consumer.subscribe/topics=, @KafkaListener, ProducerRecord),
rabbitmq (pika basic_publish routing_key, basic_consume/queue_declare, amqplib), redis (publish,
subscribe, xadd, xreadgroup), celery (@app.task/@shared_task names -> subscribe, send_task -> publish),
pubsub (Google Pub/Sub topic/subscription paths and clients), nats (publish/request/subscribe), and
`generic` for `publish("name", ...)` / `@subscribe("name")` literal-first-argument patterns that no
specific system claimed. Only literal names are recorded; `{}` stands for an interpolated part.
Entries: {name, system, evidence} under topics.publish / topics.subscribe. Test files are skipped."""
import re

from .http import Src, call_args, is_test, kwarg, lang_of, literal, positional, split_top, str_literals

VERSION = 1

_LANGS = {"py", "js", "ts", "go", "java", "kt"}
_NAME_OK = re.compile(r"^[A-Za-z0-9_.\-:/*{}$#@+]{2,200}$")


def WANTS(path):
    return lang_of(path) in _LANGS and not is_test(path)


def _name(expr):
    """Topic name from a literal expression (interpolations -> `{}`), else None."""
    lit = literal(expr or "")
    if not lit:
        return None
    s = re.sub(r"\$\{[^}]*\}|\{[^{}]*\}|%[sdv]", "{}", lit[1]).strip()
    return s if _NAME_OK.match(s) and re.search(r"[A-Za-z]", s) and s != "{}" else None


class _Out:
    def __init__(self, ctx, file, src):
        self.ctx, self.file, self.src = ctx, file, src
        self.pub, self.sub, self.claimed = [], [], set()

    def add(self, direction, system, name, offset):
        if name is None:
            return
        line = self.src.ln(offset)
        e = {"name": name, "system": system, "evidence": self.ctx.cite(self.file, line)}
        (self.pub if direction == "publish" else self.sub).append(e)
        self.claimed.add(line)

    def free(self, offset):
        return self.src.ln(offset) not in self.claimed

    def calls(self, rx, text):
        """Yield (match, split args) for each call matched by `rx` (ending at its open paren)."""
        for m in self.src.find(rx):
            yield m, split_top(call_args(text, m.end() - 1) or "")


def _bodies(text):
    return [n for n in (_name(f'"{b}"') for b in str_literals(text or "")) if n]


# -- per system ---------------------------------------------------------------------------------

_KAFKA_PUB = re.compile(r"(?<![\w$])([\w$.]*(?:[pP]roducer|[kK]afka)\w*)\.(send|send_and_wait|produce|send_message|publish)\s*(?:<[^>()]*>)?\(")
_KAFKA_SUB = re.compile(r"(?<![\w$])([\w$.]*[cC]onsumer\w*)\.(subscribe|assign)\s*\(")
_KAFKA_CTOR = re.compile(r"(?<![\w$])(?:AIO)?KafkaConsumer\s*\(")
_KAFKA_LISTENER = re.compile(r"@KafkaListener\s*\(")
_PRODUCER_RECORD = re.compile(r"new\s+ProducerRecord\s*<[^>]*>\s*\(")
_GO_TOPIC = re.compile(r"""\bTopic\s*:\s*"([^"\n]+)\"""")


def _kafka(o, t, lang):
    for m, parts in o.calls(_KAFKA_PUB, t):
        if parts:
            if parts[0].startswith("{"):
                v = kwarg(split_top(parts[0].strip("{} \n")), "topic")
            else:
                v = kwarg(parts, "topic") or parts[0]
            o.add("publish", "kafka", _name(v or ""), m.start())
    for m, parts in o.calls(_PRODUCER_RECORD, t):
        o.add("publish", "kafka", _name(parts[0]) if parts else None, m.start())
    for m, parts in o.calls(_KAFKA_SUB, t):
        v = kwarg(parts, "topics", "topic")
        if v is None:
            v = parts[0] if parts else ""
            if v.startswith("{"):
                v = kwarg(split_top(v.strip("{} \n")), "topics", "topic") or ""
        for n in _bodies(v):
            o.add("subscribe", "kafka", n, m.start())
    for m, parts in o.calls(_KAFKA_CTOR, t):
        for p in parts:
            if re.match(r"^[A-Za-z_]\w*\s*=", p):
                break
            o.add("subscribe", "kafka", _name(p), m.start())
    for m, parts in o.calls(_KAFKA_LISTENER, t):
        v = kwarg(parts, "topics", "value")
        for n in _bodies(v):
            o.add("subscribe", "kafka", n, m.start())
    if lang == "go" and re.search(r"kafka|sarama", t):
        for m in _GO_TOPIC.finditer(t):
            ctxt = t[max(0, m.start() - 300):m.start()]
            reader = re.search(r"Reader|ConsumerConfig|Consum", ctxt)
            o.add("subscribe" if reader else "publish", "kafka", _name(f'"{m.group(1)}"'), m.start())


_AMQP_HINT = re.compile(r"pika|amqp|rabbit", re.I)
_AMQP_PUB = re.compile(r"\.(basic_publish|sendToQueue|publish|Publish|PublishWithContext)\s*\(")
_AMQP_SUB = re.compile(r"\.(basic_consume|queue_declare|consume|assertQueue|declare_queue|get_queue|QueueDeclare|Consume)\s*\(")


def _rabbit(o, t, lang):
    if not _AMQP_HINT.search(t):
        return
    for m, parts in o.calls(_AMQP_PUB, t):
        verb = m.group(1)
        pos = positional(parts)
        rk = kwarg(parts, "routing_key")
        if rk is None:
            if verb == "basic_publish" and len(pos) > 1:
                rk = pos[1]
            elif verb == "sendToQueue" and pos:
                rk = pos[0]
            elif verb in ("publish", "PublishWithContext", "Publish") and lang != "py":
                i = 2 if verb == "PublishWithContext" else 1
                rk = pos[i] if len(pos) > i else None
        o.add("publish", "rabbitmq", _name(rk) if rk else None, m.start())
    for m, parts in o.calls(_AMQP_SUB, t):
        pos = positional(parts)
        q = kwarg(parts, "queue", "queue_name", "name")
        if q is None:
            q = pos[0] if pos else None
        o.add("subscribe", "rabbitmq", _name(q) if q else None, m.start())


_REDIS_HINT = re.compile(r"redis", re.I)
_REDIS_CALL = re.compile(r"(?<![\w$])([\w$.]+)\.(publish|Publish|subscribe|Subscribe|psubscribe|pSubscribe|PSubscribe|"
                         r"xadd|xAdd|XAdd|xreadgroup|xreadGroup|xReadGroup|XReadGroup|xread|xRead|XRead)\s*\(")


def _redis(o, t, lang):
    if not _REDIS_HINT.search(t):
        return
    for m, parts in o.calls(_REDIS_CALL, t):
        if not o.free(m.start()):
            continue
        verb = m.group(2).lower()
        if parts and (parts[0] == "ctx" or "context." in parts[0]):
            parts = parts[1:]
        if verb in ("publish", "xadd"):
            o.add("publish", "redis", _name(parts[0]) if parts else None, m.start())
        elif verb in ("subscribe", "psubscribe"):
            for p in parts:
                o.add("subscribe", "redis", _name(p), m.start())
        else:
            for p in parts:
                for k in re.findall(r"""(?:^|[{,]\s*)["']([^"']+)["']\s*:|key\s*:\s*["']([^"']+)["']""", p):
                    o.add("subscribe", "redis", _name(f'"{k[0] or k[1]}"'), m.start())


_NATS_HINT = re.compile(r"nats", re.I)
_NATS_CALL = re.compile(r"(?<![\w$])([\w$.]+)\.(publish|Publish|request|Request|subscribe|Subscribe|QueueSubscribe|"
                        r"queue_subscribe|SubscribeSync|ChanSubscribe)\s*\(")


def _nats(o, t, lang):
    if not _NATS_HINT.search(t):
        return
    for m, parts in o.calls(_NATS_CALL, t):
        if not o.free(m.start()):
            continue
        if parts and parts[0] in ("ctx", "context.Background()"):
            parts = parts[1:]
        direction = "publish" if m.group(2).lower() in ("publish", "request") else "subscribe"
        o.add(direction, "nats", _name(parts[0]) if parts else None, m.start())


_CELERY_TASK = re.compile(r"@[ \t]*[\w.]*(?:shared_task|task)\b(\((?:[^()]|\([^()]*\))*\))?[ \t]*\n[ \t]*(?:@[^\n]*\n[ \t]*)*"
                          r"(?:async\s+)?def\s+(\w+)")
_SEND_TASK = re.compile(r"\.send_task\s*\(")


def _celery(o, t, lang):
    if lang != "py" or not re.search(r"celery|shared_task", t):
        return
    for m in _CELERY_TASK.finditer(t):
        parts = split_top((m.group(1) or "")[1:-1])
        nm = _name(kwarg(parts, "name") or "") or m.group(2)
        o.add("subscribe", "celery", nm, m.start())
    for m, parts in o.calls(_SEND_TASK, t):
        o.add("publish", "celery", _name(parts[0]) if parts else None, m.start())


_PUBSUB_HINT = re.compile(r"pubsub|PubSub|Pub/Sub", re.I)
_PS_PATH = re.compile(r"projects/[^/\s\"'`]+/(topics|subscriptions)/([\w.\-{}$]+)")
_PS_CALL = re.compile(r"(?<![\w$])(?:[\w$.]+\.)?(topic_path|subscription_path|topic|Topic|subscription|Subscription)\s*\(")


def _pubsub(o, t, lang):
    if not _PUBSUB_HINT.search(t):
        return
    for m in _PS_PATH.finditer(t):
        o.add("publish" if m.group(1) == "topics" else "subscribe", "pubsub",
              _name(f'"{m.group(2)}"'), m.start())
    for m, parts in o.calls(_PS_CALL, t):
        if not parts:
            continue
        arg = parts[-1] if m.group(1).endswith("_path") else parts[0]
        o.add("publish" if m.group(1).lower().startswith("topic") else "subscribe", "pubsub",
              _name(arg), m.start())


_GEN_PUB = re.compile(r"(?<![\w$])(?:[\w$]+\.)*publish\s*\(")
_GEN_SUB = re.compile(r"(?<![\w$])(?:[\w$]+\.)*subscribe\s*\(")
_GEN_DEC = re.compile(r"@[ \t]*(?:[\w$]+\.)*subscribe\s*\(")


def _generic(o, t, lang):
    for m, parts in o.calls(_GEN_PUB, t):
        if o.free(m.start()) and parts and not re.match(r"^(def|function|async)\b", t[max(0, m.start() - 6):m.start()].strip()):
            first = kwarg(parts, "topic", "channel") or parts[0]
            o.add("publish", "generic", _name(first), m.start())
    for rx in (_GEN_DEC, _GEN_SUB):
        for m, parts in o.calls(rx, t):
            if o.free(m.start()) and parts:
                o.add("subscribe", "generic", _name(kwarg(parts, "topic") or parts[0]), m.start())


def scan(ctx, path, text):
    lang = lang_of(path)
    o = _Out(ctx, path, Src(text, lang))
    t = o.src.text
    for fn in (_kafka, _celery, _rabbit, _pubsub, _redis, _nats, _generic):
        fn(o, t, lang)
    return {"topics": {"publish": o.pub, "subscribe": o.sub}}
