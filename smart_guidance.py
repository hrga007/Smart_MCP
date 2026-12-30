"""Managed user-level guidance for Codex. No personal content is shipped."""
from pathlib import Path
import os

BEGIN = "<!-- smart-mcp:begin -->"
END = "<!-- smart-mcp:end -->"
BLOCK = f"""{BEGIN}
## SMaRT

- Zadani jezik odgovora i izvještaja je hrvatski. Ako korisnik zatraži drugi jezik, slijedi njegov zahtjev.
- Na početku nove radne sesije automatski upotrijebi SMaRT ($smart) i pozovi smart_mcp.get_briefing za temu zadatka. U zakazanim pregledima koristi točan naziv teme iz zadatka. Zadrži session_id za isti zadatak i ne ponavljaj uvodni poziv pri svakoj poruci.
- Provjeri relevantno znanje prije nego što tražiš podatke koje korisnik već ima u bazi. Razlikuj činjenice, odluke, prijedloge i otvorena pitanja. Bilježi korisne provjerene informacije i izričite ispravke u skladu s uputama korisnika.
- Pošti i dokumentima pristupaj samo kad je to potrebno za zahtjev ili odobreni pregled. Ne spremaj tajne. Poštuj korisnikov izbor da preskoči SMaRT ili memoriju.
- Ako SMaRT nije dostupan, nastavi s radom i navedi ograničenje samo kad utječe na rezultat.
{END}"""


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def instruction_files(codex):
    # Codex loads the first nonempty user-level file. Keep the base working
    # after removal of a temporary override, without activating an empty one.
    base = codex / "AGENTS.md"
    override = codex / "AGENTS.override.md"
    for path in (base, override):
        if path.is_symlink() or path.resolve() != codex.resolve() / path.name:
            raise ValueError(f"Unexpected linked instruction file: {path.name}")
    paths = [base]
    if override.exists() and override.read_text("utf-8-sig").strip():
        paths.append(override)
    return paths


def with_guidance(original):
    """Preserve UTF-8 BOM, surrounding bytes and the local newline convention."""
    original.decode("utf-8-sig")
    start, end = BEGIN.encode(), END.encode()
    nl = b"\r\n" if b"\r\n" in original else b"\n"
    block = BLOCK.encode().replace(b"\n", nl)
    if start not in original and end not in original:
        gap = nl * 2 if original.removeprefix(b"\xef\xbb\xbf").strip() else b""
        return original + gap + block + nl
    if original.count(start) != 1 or original.count(end) != 1 or original.index(start) >= original.index(end):
        raise ValueError("Ambiguous SMaRT markers. Existing Codex instructions left unchanged.")
    if block not in original:
        raise ValueError("Customized SMaRT guidance detected. Review the existing block before updating.")
    return original


def check_guidance(codex):
    for path in instruction_files(codex):
        data = path.read_bytes()
        if with_guidance(data) != data:
            raise RuntimeError(f"SMaRT guidance missing in {path.name}")
    print("OK global SMaRT instructions and Croatian default")
