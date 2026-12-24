import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from entrada import Archive, Inbox


class TestEntrada(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.note = self.folder / "nota.md"
        self.note.write_bytes(b"primeira")
        self.server = Archive(":memory:")
        self.addCleanup(self.server.db.close)
        self.client = Inbox(self.folder, "projeto")

    def tick(self):
        return self.client.scan(self.server.accept)

    def history(self):
        return [r[0] for r in self.server.db.execute("SELECT data FROM versions ORDER BY id")]

    def test_edit_delete(self):
        self.tick()
        self.tick()
        self.note.write_bytes(b"incompleta")
        self.tick()
        self.note.write_bytes(b"final")
        self.tick()
        self.tick()
        self.note.unlink()
        self.tick()
        self.assertEqual(self.history(), [b"primeira", b"final"])

    def test_offline(self):
        def offline(*args):
            raise ConnectionError("Offline")
        self.tick()
        self.client.scan(offline)
        self.assertEqual(self.history(), [])
        self.tick()
        self.assertEqual(self.history(), [b"primeira"])

    def test_lost_ack_restart(self):
        def lost(*args):
            self.server.accept(*args)
            raise TimeoutError("Sem resposta")
        self.tick()
        self.client.scan(lost)
        self.client = Inbox(self.folder, "projeto")
        self.tick()
        self.tick()
        self.assertEqual(self.history(), [b"primeira"])

    def test_scope(self):
        for name in ["outro.txt", ".oculto.md", "falso.pdf", "~temp.md"]:
            (self.folder / name).write_bytes(b"ignorar")
        (self.folder / "sub").mkdir()
        (self.folder / "sub" / "privado.md").write_bytes(b"ignorar")
        (self.folder / "obra.bib").write_bytes(b"@misc{a,title={A}}")
        (self.folder / "artigo.pdf").write_bytes(b"%PDF-1.4 mock")
        self.tick()
        self.tick()
        self.assertCountEqual(self.history(), [b"primeira", b"@misc{a,title={A}}", b"%PDF-1.4 mock"])

    def test_integrity(self):
        with self.assertRaises(ValueError):
            self.server.accept("projeto", "nota.md", b"divergente", "x")
        self.assertEqual(self.history(), [])

if __name__ == "__main__":
    unittest.main()
