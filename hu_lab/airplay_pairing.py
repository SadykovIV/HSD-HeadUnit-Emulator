"""AirPlay Pair Setup and Pair Verify for an explicitly started lab receiver."""
from hashlib import sha512
import hmac
import secrets

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .receiver_keys import private_file

# RFC 5054, Appendix A, 3072-bit group.
N = int("""
FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74
020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437
4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED
EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05
98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB
9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B
E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183
995497CEA956AE515D2261898FA051015728E5A8AAAC42DAD33170D04507A33A
85521ABDF1CBA64ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4C7AB
F5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6BF12FFA06D98A0864D8
7602733EC86A64521F2B18177B200CBBE117577A615D6C770988C0BAD946E208
E24FA074E5AB3143DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF
""".replace("\n", ""), 16)


def derive(secret, salt, info):
    return HKDF(hashes.SHA512(), 32, salt.encode(), info.encode()).derive(secret)


def pair_key(secret, name):
    return derive(secret, name + "-Salt", name + "-Info")


def tlv(*items):
    out = bytearray()
    for tag, value in items:
        for i in range(0, len(value), 255):
            part = value[i:i+255]
            out.extend((tag, len(part)))
            out.extend(part)
    return bytes(out)


def parse(data):
    result = {}
    i = 0
    while i < len(data):
        if i + 2 > len(data) or i + 2 + data[i+1] > len(data):
            raise ValueError("Повреждённый TLV8")
        tag, size = data[i:i+2]
        result.setdefault(tag, bytearray()).extend(data[i+2:i+2+size])
        i += size + 2
    return {k: bytes(v) for k, v in result.items()}


def digest(*parts):
    return sha512(b"".join(parts)).digest()


def pad(n):
    return n.to_bytes(384, "big")


class Pairing:
    secret = None
    expected = None

    def __init__(self, directory):
        self.directory = directory
        key = private_file(directory, "airplay.key", lambda: Ed25519PrivateKey.generate().private_bytes_raw())
        self.signer = Ed25519PrivateKey.from_private_bytes(key.read_bytes())
        self.public = self.signer.public_key().public_bytes_raw()
        self.name = digest(self.public)[:6].hex(":").upper().encode()

    def controller(self, name):
        return "controller-" + digest(name)[:20].hex() + ".pub"

    def exchange(self, path, body):
        values = parse(body)
        step = values[6]
        if self.secret or (step != b"\1" and (path, step) != self.expected):
            raise ValueError("Нарушена последовательность сопряжения AirPlay")
        self.expected = None
        if path == "/pair-setup":
            if step == b"\1":
                if values.get(0) != b"\0":
                    raise ValueError("Для этого подключения требуется аппаратная авторизация MFi")
                self.salt, self.b = secrets.token_bytes(16), secrets.randbits(384)
                x = int.from_bytes(digest(self.salt, digest(b"Pair-Setup:3939")), "big")
                self.v = pow(5, x, N)
                k = int.from_bytes(digest(pad(N), pad(5)), "big")
                self.B = pad((k * self.v + pow(5, self.b, N)) % N)
                self.expected = (path, b"\3")
                return tlv((6, b"\2"), (2, self.salt), (3, self.B))
            if step == b"\3":
                A = values[3]
                if len(A) != 384 or not 0 < int.from_bytes(A, "big") < N:
                    raise ValueError("Недопустимый ключ SRP")
                u = int.from_bytes(digest(A, self.B), "big")
                s = pow(int.from_bytes(A, "big") * pow(self.v, u, N), self.b, N)
                self.session = digest(pad(s).lstrip(b"\0"))
                xor = bytes(x ^ y for x, y in zip(digest(pad(N)), digest(b"\5")))
                proof = digest(xor, digest(b"Pair-Setup"), self.salt, A, self.B, self.session)
                if not hmac.compare_digest(proof, values[4]):
                    raise ValueError("Проверка SRP не пройдена")
                self.expected = (path, b"\5")
                return tlv((6, b"\4"), (4, digest(A, proof, self.session)))
            if step == b"\5":
                box = ChaCha20Poly1305(pair_key(self.session, "Pair-Setup-Encrypt"))
                peer = parse(box.decrypt(b"\0"*4 + b"PS-Msg05", values[5], None))
                name, key = peer[1], peer[3]
                sign = pair_key(self.session, "Pair-Setup-Controller-Sign")
                Ed25519PublicKey.from_public_bytes(key).verify(peer[10], sign + name + key)
                if private_file(self.directory, self.controller(name), lambda: key).read_bytes() != key:
                    raise ValueError("Изменился ключ отправителя AirPlay")
                sign = pair_key(self.session, "Pair-Setup-Accessory-Sign")
                signature = self.signer.sign(sign + self.name + self.public)
                reply = tlv((1, self.name), (3, self.public), (10, signature))
                return tlv((6, b"\6"), (5, box.encrypt(b"\0"*4 + b"PS-Msg06", reply, None)))
        if path == "/pair-verify":
            if step == b"\1":
                ephemeral = X25519PrivateKey.generate()
                self.remote = values[3]
                self.local = ephemeral.public_key().public_bytes_raw()
                self.shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(self.remote))
                self.box = ChaCha20Poly1305(pair_key(self.shared, "Pair-Verify-Encrypt"))
                sig = self.signer.sign(self.local + self.name + self.remote)
                reply = self.box.encrypt(b"\0"*4 + b"PV-Msg02", tlv((1, self.name), (10, sig)), None)
                self.expected = (path, b"\3")
                return tlv((6, b"\2"), (3, self.local), (5, reply))
            if step == b"\3":
                peer = parse(self.box.decrypt(b"\0"*4 + b"PV-Msg03", values[5], None))
                path = self.directory / self.controller(peer[1])
                if not path.is_file():
                    return tlv((6, b"\4"), (7, b"\2"))
                Ed25519PublicKey.from_public_bytes(path.read_bytes()).verify(
                    peer[10], self.remote + peer[1] + self.local)
                self.secret = self.shared
                return tlv((6, b"\4"))
        raise ValueError("Неизвестный шаг сопряжения AirPlay")
