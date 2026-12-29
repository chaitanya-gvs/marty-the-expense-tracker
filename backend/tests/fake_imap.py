"""A small IMAP server with Gmail's extensions, enough for ImapSession."""
import imaplib
import re
import socketserver
import threading
from dataclasses import dataclass, field

ALL_MAIL = '"[Gmail]/All Mail"'
TRASH = '"[Gmail]/Bin"'
SPAM = '"[Gmail]/Spam"'


@dataclass
class Message:
    msgid: int
    thrid: int
    raw: bytes = b"Subject: hi\r\n\r\nbody\r\n"


@dataclass
class Folder:
    flags: str = ""
    messages: list = field(default_factory=list)  # oldest first; UID is position + 1


class FakeImap(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, messages=(), folders=None):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.folders = folders or {
            '"INBOX"': Folder("\\HasNoChildren"),
            ALL_MAIL: Folder("\\All \\HasNoChildren", list(messages)),
            TRASH: Folder("\\HasNoChildren \\Trash"),
            SPAM: Folder("\\HasNoChildren \\Junk"),
        }
        self.searches: dict[str, list[int]] = {}  # query -> msgids; default: everything
        self.login_reply = "OK done"
        self.drops = 0  # how many UID commands to answer by hanging up
        self.flag_updates = False  # send an unasked-for FLAGS line, as Gmail may
        self.commands: list[str] = []
        self.queries: list[str] = []
        self.logins = 0
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    def connect(self) -> imaplib.IMAP4:
        return imaplib.IMAP4("127.0.0.1", self.server_address[1], timeout=5)

    def stop(self):
        self.shutdown()
        self.server_close()


class _Handler(socketserver.StreamRequestHandler):
    def send(self, line):
        self.wfile.write(line.encode() + b"\r\n")

    def handle(self):
        server, folder = self.server, None
        self.send("* OK ready")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode().rstrip("\r\n")
            literal = re.search(r"\{(\d+)\}$", text)
            query = None
            if literal:
                self.send("+ go on")
                query = self.rfile.read(int(literal[1])).decode()
                self.rfile.readline()
                text = text[: literal.start()].rstrip()
            tag, _, command = text.partition(" ")
            name = command.split(" ")[0].upper()
            server.commands.append("LOGIN" if name == "LOGIN" else command)

            if name == "CAPABILITY":
                self.send("* CAPABILITY IMAP4rev1")
            elif name == "LOGIN":
                server.logins += 1
                self.send(f"{tag} {server.login_reply}")
                continue
            elif name == "LIST":
                for folder_name, item in server.folders.items():
                    self.send(f'* LIST ({item.flags}) "/" {folder_name}')
            elif name == "EXAMINE":
                folder = server.folders[command.split(" ", 1)[1]]
                self.send(f"* {len(folder.messages)} EXISTS")
            elif name == "LOGOUT":
                self.send("* BYE bye")
                self.send(f"{tag} OK done")
                return
            elif name == "UID":
                if server.drops:
                    server.drops -= 1
                    return
                self.uid(command.split(" ", 2)[1].upper(), command, query, folder)
            else:
                self.send(f"{tag} BAD not supported")
                continue
            self.send(f"{tag} OK done")

    def uid(self, verb, command, query, folder):
        messages = folder.messages
        if verb == "SEARCH":
            by_id = re.search(r"X-GM-(MSGID|THRID) (\d+)", command)
            if by_id:
                attribute = by_id[1].lower()
                found = [i for i, m in enumerate(messages, 1) if getattr(m, attribute) == int(by_id[2])]
            else:
                self.server.queries.append(query)
                wanted = self.server.searches.get(query)
                found = [i for i, m in enumerate(messages, 1) if wanted is None or m.msgid in wanted]
            self.send("* SEARCH " + " ".join(map(str, found)) if found else "* SEARCH")
            return
        if self.server.flag_updates:
            self.send("* 1 FETCH (UID 1 FLAGS (\\Seen))")
        partial = re.search(r"<0\.(\d+)>", command)
        for uid in map(int, command.split(" ")[2].split(",")):
            message = messages[uid - 1]
            head = f"* {uid} FETCH (X-GM-THRID {message.thrid} X-GM-MSGID {message.msgid} UID {uid}"
            if "BODY" in command:
                raw = message.raw[: int(partial[1])] if partial else message.raw
                section = "BODY[]<0>" if partial else "BODY[]"
                self.send(f"{head} {section} {{{len(raw)}}}")
                self.wfile.write(raw)
                self.send(")")
            else:
                self.send(head + ")")
