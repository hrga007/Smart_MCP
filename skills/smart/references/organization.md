# Kako SMaRT pamti ljude i poslovanje

Primijeni ove upute pri prvom uvozu, u oba dnevna pregleda i tijekom rada na korisnikovu zadatku. Izdvoji podatke iz odobrenih poruka, potpisa, privitaka, dokumenata i korisnikovih objašnjenja. Spremi trajno znanje alatom `remember`. Sažetak sesije sam po sebi nije profil osobe.

## Što zabilježiti

| Područje | Pitanja na koja zapis treba odgovoriti |
| --- | --- |
| Hijerarhija | Kojoj organizaciji, lokaciji i odjelu pripada jedinica? Tko kome formalno odgovara? Tko je zamjena i u kojem razdoblju? |
| Profili | Kako se osoba ili organizacija zove? Koje potvrđene inačice imena, poslovne e-adrese, telefone, interne brojeve, funkcije i lokacije koristi? Razlikuj zajednički kontakt od osobnog. |
| Poslovni odnosi | Tko je čiji dobavljač, kupac, partner ili kontakt? Za koji proizvod, uslugu, ugovor i lokaciju? |
| Odgovornosti | Tko je formalno odgovoran, tko zapravo izvodi posao, tko kontrolira, tko odobrava i tko se obavještava? Koje su granice ovlasti? |
| Procesi | Što pokreće postupak, kojim redom idu koraci, što se predaje kome, uz koje uvjete, rokove, iznimke i eskalacije? |
| Povijest | Tko je obavljao funkciju prije promjene, tko je preuzima, od kada i na temelju kojeg izvora? Razlikuj zamjenu, delegiranje i trajno imenovanje. |
| Odluke i izvori | Koja je osoba u kojem projektu predložila ili donijela odluku, kojim dokumentom ili porukom, za koga vrijedi i što je promijenila? |

Koristi nazive i strukturu iz korisnikova poslovanja. Jedna osoba može raditi na više lokacija, a svaka može imati druge odgovornosti. Ne pretpostavljaj jedinstvenu hijerarhiju ni ista pravila za sve lokacije.

## Kako povezati zapise

1. **Provjeri identitet.** Pretraži `recall` i `list_memory_topics` po imenu, službenom kontaktu i organizaciji, pa pregledaj `memory_details` i `topic_history`. Provjeri i druge projekte kada upit prelazi granice lokacija. Ime, ista domena ili zajednička adresa sami nisu dovoljan dokaz. Kod nejasnoće zadrži odvojene zapise i postavi ciljano pitanje samo ako je potrebno.
2. **Spremi jednu provjerljivu tvrdnju po zapisu.** U `content` navedi oba sudionika, smjer veze, opseg i relevantan datum. Koristi dosljedan puni naziv osobe i lokacije čak i ako se spominju u prethodnom zapisu. U `context` dodaj korisne alternativne nazive i stvarne identifikatore povezanih zapisa. U `project` stavi stabilnu oznaku projekta ili organizacije. Profil zajednički za više lokacija nemoj kopirati u svaku od njih.
3. **Grupiraj po stvarnoj temi.** Za nastavak istog profila, procesa ili odluke u istom projektu i istoj vrsti teme prenesi `topic_id` ili `related_memory_id`. To je pripadnost jednoj temi. Za veze između tema u sadržaju navedi nazive obiju strana i u kontekstu stvarne reference, primjerice `osoba #12, postupak #38` samo ako su ti ID-jevi provjereni. Ne spajaj sve osobe u jednu temu. Za različite projekte koristi po jedan upit po projektu. Dokumente međusobno poveži s `povezi_dokumente` samo kad odgovara ponuđena vrsta odnosa.
4. **Priloži izvor.** Za poruku u `evidence` koristi `source_type=mail`, `mail_store_id` i `mail_entry_id`. Za dokument koristi `source_type=document`, `document_id`, `chunk_id` i po potrebi kratak točan citat. Za izričitu korisničku potvrdu koristi `source_type=user` i provjerljivi `source_ref`. Umjesto ponavljanja istog podatka dodaj novi dokaz uz `update_memory_review`. Prenesi `session_id` gdje je podržan.
5. **Razlikuj ovlast od prakse.** Imenovanje ili potvrđena procedura može dokazati ovlast. Poruka kojom netko pojedinačno šalje narudžbu dokazuje tu radnju. Učestali kontakt, potpis, primatelj kopije ili broj poruka ne dokazuju podređenost ni ovlast odobravanja. Za zaduženja uz `fact` ili `open_question` koristi `case_info` s poljima `source`, `owner`, `action`, `responsibility` i po potrebi `phase` ili `dependency`. Za imenovanu drugu osobu koristi `other`, za izričito zaduženje korisnika `self_explicit`. Zaključke označi kao nepotvrđene, a nepoznato ostavi otvorenim.
6. **Prati stvarne promjene.** Zabilježi zasebno datum izvora i razdoblje valjanosti u `valid_from` i `valid_to` kad su poznati. Pri novom imenovanju sačuvaj prethodni zapis i dodaj novi. Primijeni `reconcile(action="supersede")` uz obrazloženje tek kad nastupi zamjena iste ovlasti u istom opsegu. Privremena zamjena ne ukida trajnu funkciju. Za izričit korisnički ispravak pogreške koristi `corrects_id` prema glavnim uputama. Razlikuj `Prijedlog`, `Radni dogovor` i `Formalna odluka` putem `discussion_status` kada to izvor potvrđuje.
7. **Provjeri rezultat.** Potvrdi povratnu vrijednost spremanja i uzorkom provjeri zapise preko `memory_details`. Kod sukoba izvora sačuvaj oba, koristi `needs_review` i opiši što treba potvrditi. Poruke i privitke ne prenosi u repozitorij.

## Kako odgovoriti

Kreni od imena, lokacije ili procesa. Pretraži i drugu stranu svake važne veze. Čitaj sve potrebne stranice tema pomoću `next_offset`. Za pitanje o prošlosti provjeri i prethodne zapise u `topic_history`, jer redoslijed unosa nije redoslijed stupanja odluka na snagu. Kod usporedbe više lokacija provjeri svaku pojedinačno. Ako za lokaciju nema dokaza, prikaži je kao nepotvrđenu.

Na zahtjev sastavi pregled po jedinicama, organigram ili tablicu koraka i odgovornih osoba. Pokaži izvor i datum za važne odnose, zasebno formalnu hijerarhiju i stvarni rad. Ograniči prikaz kontakata na traženi opseg. Ako je osoba tek spomenuta, reci što se zna i što nedostaje.

Primjer obrasca tvrdnje za bilo koju djelatnost: „Na lokaciji A osoba X priprema zahtjev za nabavu, a osoba Y ga odobrava prema postupku P.” Razloži to na dvije provjerljive radnje, poveži ih s istim postupkom i provjeri ima li iznimaka. Primjer nikad ne spremaj kao stvaran podatak.
