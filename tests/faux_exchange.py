"""Faux serveur Exchange minimal, pour tester sans toucher à une vraie boîte."""
import base64, re, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape
from lxml import etree

T = "{http://schemas.microsoft.com/exchange/services/2006/types}"
M = "{http://schemas.microsoft.com/exchange/services/2006/messages}"
BASE = {"root": ("root", "Racine", None), "msgfolderroot": ("mfr", "Haut", "root"), "inbox": ("inbox", "Boîte de réception", "mfr"),
        "deleteditems": ("trash", "Éléments supprimés", "mfr"), "drafts": ("drafts", "Brouillons", "mfr"),
        "sentitems": ("sent", "Éléments envoyés", "mfr"), "junkemail": ("junk", "Courrier indésirable", "mfr")}


class Faux:
    def __init__(self, utilisateur, mdp):
        self.auth = "Basic " + base64.b64encode(f"{utilisateur}:{mdp}".encode()).decode()
        self.dossiers = {i: [n, p] for i, n, p in BASE.values()}
        self.mails, self.operations, self.verrou = {}, [], threading.RLock()

    def ajouter(self, objet, nom, email, date, dossier="inbox", lu=False, corps="Bonjour", a=("moi@exemple.fr",)):
        i = "ID" + uuid.uuid4().hex * 3
        self.mails[i] = dict(objet=objet, nom=nom, email=email, date=date, dossier=dossier, lu=lu, corps=corps, a=list(a))
        return i

    def xml_dossier(self, i):
        n, p = self.dossiers[i]
        dans = [m for m in self.mails.values() if m["dossier"] == i]
        parent = f'<t:ParentFolderId Id="{p}" ChangeKey="k"/>' if p else ""
        return (f'<t:Folder><t:FolderId Id="{i}" ChangeKey="k"/>{parent}<t:FolderClass>IPF.Note</t:FolderClass>'
                f'<t:DisplayName>{escape(n)}</t:DisplayName><t:TotalCount>{len(dans)}</t:TotalCount><t:ChildFolderCount>'
                f'{sum(d[1]==i for d in self.dossiers.values())}</t:ChildFolderCount><t:UnreadCount>{sum(not m["lu"] for m in dans)}</t:UnreadCount></t:Folder>')

    def xml_mail(self, i, complet):
        m = self.mails[i]
        bal = lambda n, e: f"<t:Mailbox><t:Name>{escape(n)}</t:Name><t:EmailAddress>{e}</t:EmailAddress></t:Mailbox>"
        x = f'<t:Message><t:ItemId Id="{i}" ChangeKey="k"/><t:ParentFolderId Id="{m["dossier"]}" ChangeKey="k"/><t:Subject>{escape(m["objet"])}</t:Subject><t:DateTimeReceived>{m["date"]}</t:DateTimeReceived><t:HasAttachments>false</t:HasAttachments>'
        if complet: x += f'<t:TextBody BodyType="Text">{escape(m["corps"])}</t:TextBody>'
        x += f'<t:Sender>{bal(m["nom"], m["email"])}</t:Sender>'
        if complet: x += "<t:ToRecipients>" + "".join(bal(a, a) for a in m["a"]) + "</t:ToRecipients>"
        return x + f'<t:From>{bal(m["nom"], m["email"])}</t:From><t:IsRead>{str(m["lu"]).lower()}</t:IsRead></t:Message>'

    def filtre(self, n, m):
        nom = etree.QName(n).localname
        if nom in ("Restriction",): return self.filtre(n[0], m)
        if nom == "And": return all(self.filtre(c, m) for c in n)
        if nom == "Or": return any(self.filtre(c, m) for c in n)
        uri, const = n.find(T + "FieldURI").get("FieldURI"), n.find(f".//{T}Constant").get("Value")
        v = {"item:Subject": m["objet"], "item:Body": m["corps"], "message:IsRead": str(int(m["lu"])),
             "item:HasAttachments": "false", "item:DateTimeReceived": m["date"]}[uri]
        if nom == "Contains": return const.lower() in v.lower()
        if "Date" in uri: v, const = v[:19], const[:19]
        return {"IsEqualTo": v == const, "IsGreaterThanOrEqualTo": v >= const, "IsLessThan": v < const}[nom]

    def repondre(self, corps):
        op = etree.fromstring(corps).find("{http://schemas.xmlsoap.org/soap/envelope/}Body")[0]
        nom = etree.QName(op).localname
        with self.verrou:
            self.operations.append((nom, corps.decode()))
            msgs = getattr(self, "op_" + nom)(op)
        r = "".join(m if m.startswith(f"<m:{nom}ResponseMessage") else f'<m:{nom}ResponseMessage ResponseClass="Success"><m:ResponseCode>NoError</m:ResponseCode>{m}</m:{nom}ResponseMessage>' for m in msgs)
        return (f'<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Header><h:ServerVersionInfo MajorVersion="15" MinorVersion="1" MajorBuildNumber="2507" MinorBuildNumber="39" Version="V2017_07_11" xmlns:h="{T[1:-1]}"/></s:Header>'
                f'<s:Body><m:{nom}Response xmlns:m="{M[1:-1]}" xmlns:t="{T[1:-1]}"><m:ResponseMessages>{r}</m:ResponseMessages></m:{nom}Response></s:Body></s:Envelope>').encode()

    def erreur(self, nom, code):
        return f'<m:{nom}ResponseMessage ResponseClass="Error"><m:MessageText>x</m:MessageText><m:ResponseCode>{code}</m:ResponseCode><m:DescriptiveLinkKey>0</m:DescriptiveLinkKey></m:{nom}ResponseMessage>'

    def id_dossier(self, n):
        i = n.get("Id")
        return BASE.get(i, (i,))[0] if "Distinguished" in n.tag else i

    def op_ResolveNames(self, op): return [self.erreur("ResolveNames", "ErrorNameResolutionNoResults")]
    def op_ConvertId(self, op): return [self.erreur("ConvertId", "ErrorInvalidIdMalformed")]

    def op_GetFolder(self, op):
        out = []
        for n in op.find(M + "FolderIds"):
            i = self.id_dossier(n)
            out.append(f"<m:Folders>{self.xml_dossier(i)}</m:Folders>" if i in self.dossiers else self.erreur("GetFolder", "ErrorFolderNotFound"))
        return out

    def op_FindFolder(self, op):
        r = [i for i in self.dossiers if i != "root"]
        return [f'<m:RootFolder TotalItemsInView="{len(r)}" IncludesLastItemInRange="true" IndexedPagingOffset="{len(r)}"><t:Folders>{"".join(map(self.xml_dossier, r))}</t:Folders></m:RootFolder>']

    def op_FindItem(self, op):
        out = []
        v = op.find(M + "IndexedPageItemView"); deb, mx = int(v.get("Offset")), int(v.get("MaxEntriesReturned"))
        restr = op.find(M + "Restriction")
        for n in op.find(M + "ParentFolderIds"):
            d = self.id_dossier(n)
            ids = [i for i, m in self.mails.items() if m["dossier"] == d and (restr is None or self.filtre(restr, m))]
            ids.sort(key=lambda i: self.mails[i]["date"], reverse=True)
            pg = ids[deb:deb + mx]; fin = deb + mx >= len(ids)
            out.append(f'<m:RootFolder IndexedPagingOffset="{deb+len(pg)}" TotalItemsInView="{len(ids)}" IncludesLastItemInRange="{str(fin).lower()}"><t:Items>{"".join(self.xml_mail(i, False) for i in pg)}</t:Items></m:RootFolder>')
        return out

    def _ids(self, op): return [n.get("Id") for n in op.find(M + "ItemIds")]
    def op_GetItem(self, op):
        return [f"<m:Items>{self.xml_mail(i, True)}</m:Items>" if i in self.mails else self.erreur("GetItem", "ErrorItemNotFound") for i in self._ids(op)]

    def op_MoveItem(self, op):
        cible, out = self.id_dossier(op.find(M + "ToFolderId")[0]), []
        for i in self._ids(op):
            if i not in self.mails: out.append(self.erreur("MoveItem", "ErrorItemNotFound")); continue
            m = self.mails.pop(i); m["dossier"] = cible; j = "ID" + uuid.uuid4().hex * 3; self.mails[j] = m
            out.append(f'<m:Items><t:Message><t:ItemId Id="{j}" ChangeKey="k"/></t:Message></m:Items>')
        return out

    def op_CreateFolder(self, op):
        n = op.find(f".//{T}DisplayName").text; p = self.id_dossier(op.find(M + "ParentFolderId")[0])
        if any(d == [n, p] for d in self.dossiers.values()): return [self.erreur("CreateFolder", "ErrorFolderExists")]
        i = "F" + uuid.uuid4().hex; self.dossiers[i] = [n, p]
        return [f'<m:Folders><t:Folder><t:FolderId Id="{i}" ChangeKey="k"/></t:Folder></m:Folders>']

    def op_CreateItem(self, op):
        assert op.get("MessageDisposition") == "SaveOnly"
        it = op.find(M + "Items")[0]
        s = it.find(T + "Subject"); b = it.find(T + "Body"); b = it.find(T + "NewBodyContent") if b is None else b
        i = self.ajouter(s.text, "Moi", "moi@exemple.fr", "2026-12-26T10:00:00Z", self.id_dossier(op.find(M + "SavedItemFolderId")[0]), True, b.text,
                         [e.text for e in it.iter(T + "EmailAddress")])
        return [f'<m:Items><t:Message><t:ItemId Id="{i}" ChangeKey="k"/></t:Message></m:Items>']

    def op_UpdateItem(self, op):
        out = []
        for ch in op.iter(T + "ItemChange"):
            i = ch.find(T + "ItemId").get("Id"); self.mails[i]["lu"] = ch.find(f".//{T}IsRead").text in ("1", "true")
            out.append(f'<m:Items><t:Message><t:ItemId Id="{i}" ChangeKey="k"/></t:Message></m:Items><m:ConflictResults><t:Count>0</t:Count></m:ConflictResults>')
        return out

    def demarrer(self):
        faux = self
        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_POST(self):
                c = self.rfile.read(int(self.headers["Content-Length"]))
                ok = self.headers.get("Authorization") == faux.auth
                r = faux.repondre(c) if ok else b""
                self.send_response(200 if ok else 401)
                if not ok: self.send_header("WWW-Authenticate", 'Basic realm="x"')
                self.send_header("Content-Type", "text/xml; charset=utf-8"); self.send_header("Content-Length", str(len(r)))
                self.end_headers(); self.wfile.write(r)
        s = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=s.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{s.server_port}/EWS/Exchange.asmx"
