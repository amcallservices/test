"""Accesso, crediti e pagamenti per la versione commerciale di Scrittore Site."""
from __future__ import annotations

import os
import uuid
import json
import hashlib
import csv
import datetime as dt
import threading
from pathlib import Path
from typing import Any
from io import StringIO

import requests
import streamlit as st
import streamlit.components.v1 as components
from project_memory import CAMPI_SALVATAGGIO_PROGETTO, CHIAVE_MEMORIA_SIDEBAR
from brain_names import nome_cervello


COMMERCIAL_VERSION = "7x"
# Alias mantenuto per compatibilità con l'app commerciale già predisposta.
COMMERCIAL_TEST_VERSION = COMMERCIAL_VERSION
DEMO_INITIAL_CREDITS = 50
SESSION_COMPONENT_PATH = Path(__file__).resolve().parent / "scrittore_site_session_component"
_session_component = components.declare_component(
    "scrittore_site_session",
    path=str(SESSION_COMPONENT_PATH),
)
# Riferimento commerciale unico per il libro standard: 75 crediti per la
# stesura delle sezioni e 10 crediti per la progettazione dell'indice.
# I controlli, le rigenerazioni, le immagini e le altre funzioni opzionali
# restano separati, così l'utente vede sempre il loro preventivo prima dell'uso.
AI_REQUEST_CREDITS = 1
STANDARD_BOOK_SECTION_CREDITS = 75
STANDARD_BOOK_INDEX_GPT_CREDITS = 10
STANDARD_BOOK_GPT_CREDITS = STANDARD_BOOK_SECTION_CREDITS + STANDARD_BOOK_INDEX_GPT_CREDITS
STANDARD_BOOK_DEEPSEEK_UNITS = STANDARD_BOOK_GPT_CREDITS
# Tariffario unico delle azioni IA. Un credito dei pacchetti principali vale
# circa €0,0667: le azioni leggere con GPT-5.4 mini restano a 1 credito,
# mentre ricerca web e revisioni GPT-5.4 usano una quota superiore in rapporto
# al costo API. Le azioni senza IA (lettura, export, CSV e modifica manuale)
# restano gratuite.
CREDIT_COSTS = {
    "scrittura_sezione": 1,
    # Le due chat usano GPT: l'avvio e i messaggi dell'utente restano gratuiti.
    "chat_sidebar_guidata": 1,
    # Chat della nicchia: dialogo leggero, primo report con ricerca, analisi
    # approfondita e prompt conclusivo sono fasi separate e trasparenti.
    # Il prompt finale non modifica mai il progetto: resta da copiare.
    "chat_nicchia_dialogo": 1,
    "chat_nicchia_report_iniziale": 5,
    "chat_nicchia_ricerca_approfondita": 8,
    "chat_nicchia_prompt_finale": 1,
    # Indice professionale GPT: ricerca 4 + generazione 6 = 10 crediti.
    "indice_ricerca_web": 4,
    # Ricerca approfondita: 3 ricerche web in parallelo (+ eventuale secondo
    # giro mirato). Indice completo approfondito: 8 + 6 = 14 crediti.
    "indice_ricerca_web_approfondita": 8,
    "indice_generazione_editoriale": 6,
    # Il voto usa il modello editoriale completo e legge l'intera struttura:
    # due crediti mantengono un margine prudente anche sugli indici più lunghi.
    "voto_indice": 2,
    # La rigenerazione completa dell'indice segue il voto editoriale,
    # ricostruisce la struttura e la ricontrolla: tariffa unica da 10.
    "rigenera_indice": 10,
    # La chat dell'indice non modifica mai la struttura corrente durante il
    # dialogo: la proposta viene pagata e creata solo su richiesta esplicita.
    "chat_indice_dialogo": 1,
    # Proposta completa dell'indice dalla chat: il costo maggiore copre la
    # rigenerazione, i controlli strutturali e l'eventuale correzione.
    "chat_indice_rigenerazione": 10,
    # L'autore può chiedere esplicitamente una struttura oltre i limiti del
    # profilo: richiede più contesto, token e tempo di elaborazione.
    "chat_indice_rigenerazione_estesa": 15,
    "verifica_fatti_web": 2,
    "audit_fatti_capitolo": 2,
    "controllo_coerenza_iniziale": 10,
    "controllo_coerenza_blocco_modificato": 1,
    # Controllo facoltativo in due fasi: prima consulta le linee guida KDP
    # ufficiali aggiornate, poi verifica il manoscritto senza alterarlo.
    "controllo_conformita_kdp": 18,
    "report_sintattico": 1,
    "metadati_kdp": 1,
    "immagine_capitolo": 5,
    "ricette_dieci": 10,
    "copyright_web_rapido": 2,
    "copyright_lotto_screening_mini": 1,
    # Si applica soltanto se il lotto è segnalato e richiede il secondo
    # passaggio con GPT-5.4 completo + ricerca web.
    "copyright_lotto_revisione_gpt54": 2,
}

# DeepSeek V4 Pro viene conteggiato in terzi di credito interni: il saldo
# mostrato all'utente resta sempre espresso in crediti interi. Tre unità
# equivalgono a un credito. Quindi un'azione DeepSeek costa un terzo della
# corrispondente azione GPT, senza usare decimali visibili all'utente.
DEEPSEEK_UNITI_PER_CREDITO = 3

# Le due chat usano GPT indipendentemente dal cervello scelto per il libro.
# La stessa regola governa addebito, preventivo e registro economico.
CHAT_SOLO_GPT_OPERAZIONI = frozenset({
    "chat_sidebar_guidata",
    "chat_nicchia_dialogo",
    "chat_nicchia_report_iniziale",
    "chat_nicchia_ricerca_approfondita",
    "chat_nicchia_prompt_finale",
    # La revisione conversazionale dell'indice usa sempre GPT, come la Chat
    # guidata: deve restituire una struttura completa e coerente anche quando
    # l'autore ha selezionato DeepSeek per la normale stesura del libro.
    "chat_indice_dialogo",
    "chat_indice_rigenerazione",
    "chat_indice_rigenerazione_correzione",
    "chat_indice_rigenerazione_estesa",
    "chat_indice_rigenerazione_estesa_correzione",
    "trascrizione_chat_sidebar_guidata",
    "trascrizione_chat_nicchia",
})


def _provider_ia_corrente() -> str:
    """Legge la scelta fatta nella sidebar senza memorizzarla nel codice."""
    return str(st.session_state.get("provider_ia", "GPT-5.4")).strip()


def usa_deepseek() -> bool:
    return _provider_ia_corrente().casefold().startswith("deepseek")


def _unita_deepseek(reason: str, amount: int) -> int:
    """Converte il tariffario GPT nell'equivalente DeepSeek Pro approvato.

    Ogni unità è un terzo di credito: una sezione, un controllo leggero o un
    blocco modificato equivalgono a un terzo del costo GPT. La parte residua viene
    custodita nel profilo dell'utente e non si perde al logout.
    """
    amount = max(1, int(amount or 1))
    tariffe = {
        # Indice professionale DeepSeek: 4 + 6 = 10 unità interne,
        # equivalenti a 3⅓ crediti. Il terzo residuo resta custodito nel saldo.
        "ricerca_preliminare_indice": 4,
        "genera_indice_controllato": 6,
        "rigenera_indice": 10,
        # Tre unità interne equivalgono a un credito: il voto DeepSeek resta
        # più conveniente, ma non viene più contabilizzato come un controllo
        # leggero da un terzo di credito.
        "voto_indice": 3,
        "verifica_fatti": 1,                      # controllo editoriale locale
        "audit_fatti": 1,
        "audit_editoriale": 1,
        "controllo_coerenza": amount,
        "controllo_conformita_kdp": amount,
        "report_sintattico": 1,
        "metadati_kdp": 1,
        "verifica_originalita_copyright_web": 1,  # non usata con DeepSeek
        "verifica_copyright_web_completa": 1,
        "verifica_copyright_web_revisione_gpt54": 1,
        "generazione_immagine": amount,           # non usata con DeepSeek
    }
    if reason == "generazione_testo":
        # Sezioni, quiz ed esempi: una unità ciascuno. Le dieci ricette
        # richiedono dieci unità, cioè circa 4 crediti DeepSeek.
        return 10 if amount >= CREDIT_COSTS["ricette_dieci"] else max(1, amount)
    return int(tariffe.get(reason, amount))
# Elenco configurato esclusivamente nei Secrets di Streamlit, per esempio:
# ADMIN_EMAILS = "nome@dominio.it, secondo@dominio.it"
# Non inserire indirizzi amministratore direttamente nel codice pubblicato.

PACKAGES = {
    "base_150": {
        "name": "Pacchetto Base — 150 crediti",
        "credits": 150,
        "amount_cents": 1000,
        "currency": "eur",
    },
    "creator_375": {
        "name": "Pacchetto Creator — 375 crediti",
        "credits": 375,
        "amount_cents": 2500,
        "currency": "eur",
    },
    "studio_750": {
        "name": "Pacchetto Studio — 750 crediti",
        "credits": 750,
        "amount_cents": 5000,
        "currency": "eur",
    },
    "professionale_1500": {
        "name": "Pacchetto Professionale — 1.500 crediti",
        "credits": 1500,
        "amount_cents": 10000,
        "currency": "eur",
    },
}

# Compatibilità temporanea: permette di accreditare checkout già creati prima
# dell'aggiornamento, senza mostrarli né renderli acquistabili nell'app.
LEGACY_PACKAGES = {
    # Pacchetto Prova (1 € / 15 crediti) ritirato: resta solo per accreditare
    # eventuali checkout già aperti, non è più acquistabile né mostrato.
    "prova_15": {"credits": 15},
    "prova_7": {"credits": 7},
    "base_100": {"credits": 100},
    "creator_260": {"credits": 260},
    "studio_530": {"credits": 530},
    "professionale_1050": {"credits": 1050},
}

# Stime trasparenti del libro standard: 75 crediti di stesura + 10 crediti
# per l'indice. Le attività opzionali restano escluse per non promettere
# crediti che l'utente potrebbe scegliere di usare diversamente.
PACKAGE_BOOK_ESTIMATES = {
    "base_150": "1 libro standard con il cervello costoso oppure 5 con il cervello economico",
    "creator_375": "4 libri standard con il cervello costoso oppure 13 con il cervello economico",
    "studio_750": "8 libri standard con il cervello costoso oppure 26 con il cervello economico",
    "professionale_1500": "17 libri standard con il cervello costoso oppure 52 con il cervello economico",
}
PACKAGE_ESTIMATE_NOTE = (
    "Calcolo trasparente: un libro standard usa 75 crediti per le sezioni e 10 "
    "per l'indice, quindi 85 crediti con il cervello costoso. Con il cervello economico il rapporto "
    "è 1:3: 85 unità interne, cioè 28⅓ crediti. Rigenerazioni, immagini, verifiche "
    "online e strumenti opzionali vengono sempre preventivati a parte."
)

# Testo commerciale prudente: i crediti residui proteggono l'utente quando
# desidera rigenerare, verificare fatti o usare strumenti aggiuntivi.
PACKAGE_HOME_GUIDE = {
    "base_150": {
        "ideal": "Ideale per: il primo manuale o progetto editoriale completo.",
        "estimate": "1 libro standard con il cervello costoso oppure 5 con il cervello economico.",
    },
    "creator_375": {
        "ideal": "Ideale per: chi pubblica più guide, manuali o Test Prep.",
        "estimate": "4 libri standard con il cervello costoso oppure 13 con il cervello economico.",
    },
    "studio_750": {
        "ideal": "Ideale per: creator, docenti e progetti editoriali continuativi.",
        "estimate": "8 libri standard con il cervello costoso oppure 26 con il cervello economico.",
    },
    "professionale_1500": {
        "ideal": "Ideale per: professionisti, scuole e cataloghi di più libri.",
        "estimate": "17 libri standard con il cervello costoso oppure 52 con il cervello economico.",
    },
}

# Ogni libro standard stimato qui include 75 crediti per le sezioni e 10 per
# l'indice: 85 crediti GPT. DeepSeek usa 85 unità interne, cioè 28⅓ crediti.
# Le quantità indicano esclusivamente libri completi, senza usare il residuo
# per attività facoltative come rigenerazioni, immagini e controlli extra.
PACKAGE_ENGINE_BOOKS = {
    "base_150": (1, 5),
    "creator_375": (4, 13),
    "studio_750": (8, 26),
    "professionale_1500": (17, 52),
}

HOME_ENGINE_ESTIMATE_COPY = {
    "Italiano": ("libri standard", "Cervello costoso / cervello economico: prova indice e prime sezioni.", "Calcolo preciso: libro standard = 75 crediti per le sezioni + 10 per l'indice. Totale del cervello costoso: 85 crediti; Cervello economico: 85 unità interne, pari a 28⅓ crediti. Rigenerazioni, immagini, verifiche online e strumenti opzionali restano esclusi."),
    "English": ("standard books", "Expensive brain / economy brain: try the outline and first sections.", "Exact calculation: a standard book uses 75 credits for sections plus 10 for the outline. Expensive brain total: 85 credits; Economy brain: 85 internal units, equal to 28⅓ credits. Regenerations, images, online checks and optional tools are excluded."),
    "Español": ("libros estándar", "Cerebro caro / cerebro económico: prueba el índice y las primeras secciones.", "Cálculo exacto: un libro estándar usa 75 créditos para las secciones y 10 para el índice. Total del cerebro caro: 85 créditos; Cerebro económico: 85 unidades internas, equivalentes a 28⅓ créditos. Regeneraciones, imágenes, verificaciones online y herramientas opcionales no se incluyen."),
    "Français": ("livres standard", "Cerveau coûteux / cerveau économique : essayez le plan et les premières sections.", "Calcul précis : un livre standard utilise 75 crédits pour les sections et 10 pour le plan. Total du cerveau coûteux : 85 crédits ; Cerveau économique : 85 unités internes, soit 28⅓ crédits. Les régénérations, images, vérifications en ligne et outils facultatifs sont exclus."),
    "Deutsch": ("Standardbücher", "„Teures Gehirn“ / „Sparsames Gehirn“: Gliederung und erste Abschnitte ausprobieren.", "Genaue Berechnung: Ein Standardbuch benötigt 75 Credits für die Abschnitte und 10 für die Gliederung. „Teures Gehirn“ insgesamt: 85 Credits; „Sparsames Gehirn“: 85 interne Einheiten, entsprechend 28⅓ Credits. Regenerierungen, Bilder, Online-Prüfungen und optionale Werkzeuge sind nicht enthalten."),
    "Română": ("cărți standard", "„Creier scump” / „Creier economic”: testează cuprinsul și primele secțiuni.", "Calcul exact: o carte standard folosește 75 de credite pentru secțiuni și 10 pentru cuprins. Total „Creier scump”: 85 de credite; „Creier economic”: 85 de unități interne, adică 28⅓ credite. Regenerările, imaginile, verificările online și instrumentele opționale nu sunt incluse."),
    "Русский": ("стандартных книг", "«Дорогой мозг» / «Экономный мозг»: попробуйте оглавление и первые разделы.", "Точный расчёт: стандартная книга использует 75 кредитов на разделы и 10 на оглавление. Всего «Дорогой мозг»: 85 кредитов; «Экономный мозг»: 85 внутренних единиц, то есть 28⅓ кредита. Повторные генерации, изображения, онлайн-проверки и дополнительные инструменты не включены."),
    "العربية": ("كتب قياسية", "العقل المكلف / العقل الاقتصادي: جرّب الفهرس والأقسام الأولى.", "حساب دقيق: يستخدم الكتاب القياسي 75 رصيداً للأقسام و10 أرصدة للفهرس. إجمالي العقل المكلف: 85 رصيداً؛ العقل الاقتصادي: 85 وحدة داخلية، أي 28⅓ رصيداً. لا يشمل ذلك إعادة التوليد أو الصور أو التحقق عبر الإنترنت أو الأدوات الاختيارية."),
    "中文": ("标准图书", "高价大脑 / 经济大脑：可试用目录和前几节。", "精确计算：一本标准图书的章节需要 75 积分，目录需要 10 积分。高价大脑总计 85 积分；经济大脑为 85 个内部单位，即 28⅓ 积分。不包括重新生成、图片、在线核查和可选工具。"),
}

CONTACT_LABELS = {
    "Italiano": "CONTATTI",
    "English": "CONTACTS",
    "Español": "CONTACTOS",
    "Français": "CONTACTS",
    "Deutsch": "KONTAKTE",
    "Română": "CONTACTE",
    "Русский": "КОНТАКТЫ",
    "العربية": "تواصل معنا",
    "中文": "联系我们",
}

# Il referral resta un servizio commerciale separato dall'editor: queste
# etichette coprono le stesse lingue selezionabili nel progetto dell'utente.
REFERRAL_COPY = {
    "Italiano": {
        "title": "🎁 Invita e guadagna crediti",
        "intro": "Condividi il tuo link personale. Il premio arriva solo dopo il primo pacchetto ammesso acquistato dall’amico invitato.",
        "link": "Il tuo link personale",
        "copy": "Tocca il link per copiarlo e condividerlo.",
        "rewards": "Premi: Base 15+10 · Creator 38+15 · Studio 75+30 · Professionale 150+50 crediti. Il primo numero va a te, il secondo al nuovo utente.",
        "registered": "Inviti registrati",
        "rewarded": "Premi assegnati",
        "pending": "In attesa del primo acquisto ammesso",
        "empty": "Non hai ancora inviti registrati.",
    },
    "English": {
        "title": "🎁 Invite friends and earn credits", "intro": "Share your personal link. Rewards are granted only after your friend’s first eligible package purchase.", "link": "Your personal link", "copy": "Tap the link to copy and share it.", "rewards": "Rewards: Base 15+10 · Creator 38+15 · Studio 75+30 · Professional 150+50 credits. The first number is yours, the second is for the new user.", "registered": "Registered referrals", "rewarded": "Rewards granted", "pending": "Waiting for the first eligible purchase", "empty": "You have no registered referrals yet."
    },
    "Español": {
        "title": "🎁 Invita y gana créditos", "intro": "Comparte tu enlace personal. La recompensa llega solo tras la primera compra elegible de la persona invitada.", "link": "Tu enlace personal", "copy": "Toca el enlace para copiarlo y compartirlo.", "rewards": "Premios: Base 15+10 · Creator 38+15 · Studio 75+30 · Profesional 150+50 créditos. El primer número es para ti y el segundo para el nuevo usuario.", "registered": "Invitaciones registradas", "rewarded": "Premios asignados", "pending": "En espera de la primera compra elegible", "empty": "Aún no tienes invitaciones registradas."
    },
    "Français": {
        "title": "🎁 Invitez et gagnez des crédits", "intro": "Partagez votre lien personnel. La récompense est attribuée après le premier achat éligible de la personne invitée.", "link": "Votre lien personnel", "copy": "Touchez le lien pour le copier et le partager.", "rewards": "Récompenses : Base 15+10 · Creator 38+15 · Studio 75+30 · Professionnel 150+50 crédits. Le premier nombre est pour vous, le second pour le nouvel utilisateur.", "registered": "Invitations enregistrées", "rewarded": "Récompenses attribuées", "pending": "En attente du premier achat éligible", "empty": "Vous n’avez encore aucune invitation enregistrée."
    },
    "Deutsch": {
        "title": "🎁 Freunde einladen und Credits verdienen", "intro": "Teile deinen persönlichen Link. Die Prämie wird erst nach dem ersten zulässigen Paketkauf der eingeladenen Person gutgeschrieben.", "link": "Dein persönlicher Link", "copy": "Tippe auf den Link, um ihn zu kopieren und zu teilen.", "rewards": "Prämien: Base 15+10 · Creator 38+15 · Studio 75+30 · Professionell 150+50 Credits. Die erste Zahl ist für dich, die zweite für den neuen Nutzer.", "registered": "Registrierte Einladungen", "rewarded": "Gutgeschriebene Prämien", "pending": "Warten auf den ersten zulässigen Kauf", "empty": "Noch keine Einladungen registriert."
    },
    "Română": {
        "title": "🎁 Invită și câștigă credite", "intro": "Distribuie linkul personal. Recompensa se acordă numai după prima achiziție eligibilă a persoanei invitate.", "link": "Linkul tău personal", "copy": "Atinge linkul pentru a-l copia și distribui.", "rewards": "Recompense: Base 15+10 · Creator 38+15 · Studio 75+30 · Profesional 150+50 credite. Primul număr este pentru tine, al doilea pentru utilizatorul nou.", "registered": "Invitații înregistrate", "rewarded": "Recompense acordate", "pending": "În așteptarea primei achiziții eligibile", "empty": "Nu ai încă invitații înregistrate."
    },
    "Русский": {
        "title": "🎁 Приглашайте и получайте кредиты", "intro": "Поделитесь личной ссылкой. Награда начисляется только после первой подходящей покупки приглашённого пользователя.", "link": "Ваша личная ссылка", "copy": "Нажмите на ссылку, чтобы скопировать и поделиться ею.", "rewards": "Награды: Base 15+10 · Creator 38+15 · Studio 75+30 · Professional 150+50 кредитов. Первое число — вам, второе — новому пользователю.", "registered": "Зарегистрированные приглашения", "rewarded": "Начисленные награды", "pending": "Ожидание первой подходящей покупки", "empty": "Зарегистрированных приглашений пока нет."
    },
    "العربية": {
        "title": "🎁 ادعُ الأصدقاء واكسب أرصدة", "intro": "شارك رابطك الشخصي. تُمنح المكافأة فقط بعد أول عملية شراء مؤهلة للشخص المدعو.", "link": "رابطك الشخصي", "copy": "اضغط على الرابط لنسخه ومشاركته.", "rewards": "المكافآت: Base ‏15+10 · Creator ‏38+15 · Studio ‏75+30 · Professional ‏150+50 رصيداً. الرقم الأول لك والثاني للمستخدم الجديد.", "registered": "الدعوات المسجلة", "rewarded": "المكافآت الممنوحة", "pending": "بانتظار أول عملية شراء مؤهلة", "empty": "لا توجد دعوات مسجلة بعد."
    },
    "中文": {
        "title": "🎁 邀请好友并赚取积分", "intro": "分享您的专属链接。只有受邀好友首次购买符合条件的套餐后才会发放奖励。", "link": "您的专属链接", "copy": "点击链接即可复制并分享。", "rewards": "奖励：Base 15+10 · Creator 38+15 · Studio 75+30 · Professional 150+50 积分。第一个数字归您，第二个数字归新用户。", "registered": "已登记邀请", "rewarded": "已发放奖励", "pending": "等待首次符合条件的购买", "empty": "您暂时没有已登记的邀请。"
    },
}

# Testi della pagina pubblica nelle stesse nove lingue offerte dall'editor.
# Il cambio lingua qui modifica solo la home: non altera un eventuale libro dell'utente.
HOME_COPY = {
    "Italiano": {"presenta":"AI di Antonino presenta", "language":"Lingua", "headline":"Scrivi il tuo libro.<br>Con metodo, qualità e controllo.", "subtitle":"Dall’idea al manoscritto finito: struttura, scrivi ed esporta il tuo libro con l’AI, mantenendo sempre il controllo.", "bonus":"🎁 50 crediti gratuiti. Nessuna carta richiesta.", "start":"Inizia gratis con 50 crediti", "login":"Accedi", "b1":"Indice professionale", "b1t":"Struttura il tuo libro con capitoli e sottocapitoli chiari, completi e flessibili.", "b2":"Scrittura guidata", "b2t":"L’AI ti affianca capitolo dopo capitolo, mantenendo coerenza e qualità.", "b3":"Word e PDF", "b3t":"Esporta il tuo libro in Word e PDF, pronto per la revisione o la pubblicazione.", "create":"Cosa puoi creare", "create_sub":"Un unico strumento, adattato al tuo progetto editoriale.", "c1":"Guide e manuali", "c1t":"Spiega, insegna e condividi le tue competenze in modo chiaro e professionale.", "c2":"Ricettari", "c2t":"Raccogli e organizza le tue ricette con stile, indice e impaginazione ordinata.", "c3":"Romanzi, quiz e test prep", "c3t":"Crea storie coinvolgenti o materiali di studio efficaci e ben strutturati."},
    "English": {"presenta":"AI by Antonino presents", "language":"Language", "headline":"Write your book.<br>With method, quality and control.", "subtitle":"From idea to finished manuscript: plan, write and export your book with AI while always remaining in control.", "bonus":"🎁 50 free credits. No card required.", "start":"Start free with 50 credits", "login":"Log in", "b1":"Professional outline", "b1t":"Structure your book with clear, complete and flexible chapters and sections.", "b2":"Guided writing", "b2t":"AI supports you chapter by chapter to preserve consistency and quality.", "b3":"Word and PDF", "b3t":"Export your book in Word and PDF, ready for review or publishing.", "create":"What you can create", "create_sub":"One tool, adapted to your editorial project.", "c1":"Guides and manuals", "c1t":"Explain, teach and share your skills clearly and professionally.", "c2":"Cookbooks", "c2t":"Collect and organize your recipes with style, an outline and tidy layout.", "c3":"Novels, quizzes and test prep", "c3t":"Create engaging stories or effective, well-structured study material."},
    "Español": {"presenta":"La IA de Antonino presenta", "language":"Idioma", "headline":"Escribe tu libro.<br>Con método, calidad y control.", "subtitle":"De la idea al manuscrito final: estructura, escribe y exporta tu libro con IA manteniendo siempre el control.", "bonus":"🎁 50 créditos gratis. No se necesita tarjeta.", "start":"Empieza gratis con 50 créditos", "login":"Iniciar sesión", "b1":"Índice profesional", "b1t":"Estructura tu libro con capítulos y secciones claros, completos y flexibles.", "b2":"Escritura guiada", "b2t":"La IA te acompaña capítulo a capítulo para mantener coherencia y calidad.", "b3":"Word y PDF", "b3t":"Exporta tu libro en Word y PDF, listo para revisar o publicar.", "create":"Qué puedes crear", "create_sub":"Una sola herramienta adaptada a tu proyecto editorial.", "c1":"Guías y manuales", "c1t":"Explica, enseña y comparte tus conocimientos de forma clara y profesional.", "c2":"Recetarios", "c2t":"Reúne y organiza tus recetas con estilo, índice y maquetación ordenada.", "c3":"Novelas, cuestionarios y test prep", "c3t":"Crea historias atractivas o materiales de estudio eficaces y bien estructurados."},
    "Français": {"presenta":"L’IA d’Antonino présente", "language":"Langue", "headline":"Écrivez votre livre.<br>Avec méthode, qualité et contrôle.", "subtitle":"De l’idée au manuscrit final : structurez, écrivez et exportez votre livre avec l’IA, tout en gardant le contrôle.", "bonus":"🎁 50 crédits offerts. Aucune carte requise.", "start":"Commencer avec 50 crédits", "login":"Se connecter", "b1":"Plan professionnel", "b1t":"Structurez votre livre avec des chapitres et sections clairs, complets et flexibles.", "b2":"Rédaction guidée", "b2t":"L’IA vous accompagne chapitre après chapitre pour préserver cohérence et qualité.", "b3":"Word et PDF", "b3t":"Exportez votre livre en Word et PDF, prêt pour la relecture ou la publication.", "create":"Ce que vous pouvez créer", "create_sub":"Un seul outil adapté à votre projet éditorial.", "c1":"Guides et manuels", "c1t":"Expliquez, enseignez et partagez vos compétences clairement et professionnellement.", "c2":"Livres de recettes", "c2t":"Rassemblez et organisez vos recettes avec style, sommaire et mise en page soignée.", "c3":"Romans, quiz et test prep", "c3t":"Créez des histoires captivantes ou des supports d’étude efficaces et structurés."},
    "Deutsch": {"presenta":"Antoninos KI präsentiert", "language":"Sprache", "headline":"Schreiben Sie Ihr Buch.<br>Mit Methode, Qualität und Kontrolle.", "subtitle":"Von der Idee bis zum fertigen Manuskript: Planen, schreiben und exportieren Sie Ihr Buch mit KI und behalten Sie die Kontrolle.", "bonus":"🎁 50 kostenlose Credits. Keine Karte erforderlich.", "start":"Kostenlos mit 50 Credits starten", "login":"Anmelden", "b1":"Professionelle Gliederung", "b1t":"Strukturieren Sie Ihr Buch mit klaren, vollständigen und flexiblen Kapiteln und Abschnitten.", "b2":"Geführtes Schreiben", "b2t":"Die KI begleitet Sie Kapitel für Kapitel für Konsistenz und Qualität.", "b3":"Word und PDF", "b3t":"Exportieren Sie Ihr Buch als Word und PDF – bereit zur Überarbeitung oder Veröffentlichung.", "create":"Was Sie erstellen können", "create_sub":"Ein Werkzeug, angepasst an Ihr redaktionelles Projekt.", "c1":"Ratgeber und Handbücher", "c1t":"Erklären, lehren und teilen Sie Ihr Wissen klar und professionell.", "c2":"Kochbücher", "c2t":"Sammeln und organisieren Sie Rezepte mit Stil, Inhaltsverzeichnis und ordentlichem Layout.", "c3":"Romane, Quiz und Test Prep", "c3t":"Erstellen Sie fesselnde Geschichten oder wirksame, gut strukturierte Lernmaterialien."},
    "Română": {"presenta":"AI-ul lui Antonino prezintă", "language":"Limbă", "headline":"Scrie-ți cartea.<br>Cu metodă, calitate și control.", "subtitle":"De la idee la manuscrisul final: structurează, scrie și exportă cartea cu AI, păstrând mereu controlul.", "bonus":"🎁 50 de credite gratuite. Fără card.", "start":"Începe gratuit cu 50 de credite", "login":"Autentificare", "b1":"Cuprins profesional", "b1t":"Structurează cartea cu capitole și secțiuni clare, complete și flexibile.", "b2":"Scriere ghidată", "b2t":"AI-ul te însoțește capitol cu capitol pentru coerență și calitate.", "b3":"Word și PDF", "b3t":"Exportă cartea în Word și PDF, gata pentru revizuire sau publicare.", "create":"Ce poți crea", "create_sub":"Un singur instrument adaptat proiectului tău editorial.", "c1":"Ghiduri și manuale", "c1t":"Explică, predă și împărtășește competențele tale clar și profesionist.", "c2":"Cărți de rețete", "c2t":"Adună și organizează rețetele cu stil, cuprins și paginare ordonată.", "c3":"Romane, quiz-uri și test prep", "c3t":"Creează povești captivante sau materiale de studiu eficiente și bine structurate."},
    "Русский": {"presenta":"ИИ Антонино представляет", "language":"Язык", "headline":"Напишите свою книгу.<br>С методом, качеством и контролем.", "subtitle":"От идеи до готовой рукописи: планируйте, пишите и экспортируйте книгу с ИИ, сохраняя полный контроль.", "bonus":"🎁 50 бесплатных кредитов. Карта не нужна.", "start":"Начать с 50 кредитами", "login":"Войти", "b1":"Профессиональная структура", "b1t":"Стройте книгу из ясных, полных и гибких глав и разделов.", "b2":"Направляемое написание", "b2t":"ИИ помогает глава за главой сохранять связность и качество.", "b3":"Word и PDF", "b3t":"Экспортируйте книгу в Word и PDF для редактирования или публикации.", "create":"Что можно создать", "create_sub":"Один инструмент для вашего издательского проекта.", "c1":"Руководства и пособия", "c1t":"Объясняйте, обучайте и делитесь знаниями ясно и профессионально.", "c2":"Кулинарные книги", "c2t":"Собирайте и систематизируйте рецепты со стилем и удобной структурой.", "c3":"Романы, тесты и подготовка", "c3t":"Создавайте увлекательные истории и эффективные учебные материалы."},
    "العربية": {"presenta":"ذكاء أنطونينو الاصطناعي يقدّم", "language":"اللغة", "headline":"اكتب كتابك.<br>بمنهجية وجودة وتحكم.", "subtitle":"من الفكرة إلى المخطوطة النهائية: نظّم واكتب وصدّر كتابك بالذكاء الاصطناعي مع الحفاظ على التحكم الكامل.", "bonus":"🎁 50 رصيداً مجانياً. لا تحتاج إلى بطاقة.", "start":"ابدأ مجاناً مع 50 رصيداً", "login":"تسجيل الدخول", "b1":"فهرس احترافي", "b1t":"نظّم كتابك بفصول وأقسام واضحة وكاملة ومرنة.", "b2":"كتابة موجهة", "b2t":"يرافقك الذكاء الاصطناعي فصلاً بعد فصل للحفاظ على الاتساق والجودة.", "b3":"Word وPDF", "b3t":"صدّر كتابك بصيغة Word وPDF جاهزاً للمراجعة أو النشر.", "create":"ما الذي يمكنك إنشاؤه", "create_sub":"أداة واحدة تتكيف مع مشروعك التحريري.", "c1":"أدلة وكتيبات", "c1t":"اشرح وعلّم وشارك خبراتك بوضوح واحتراف.", "c2":"كتب وصفات", "c2t":"اجمع وصفاتك ونظّمها بأسلوب وفهرس وتنسيق مرتب.", "c3":"روايات واختبارات", "c3t":"أنشئ قصصاً ممتعة أو مواد دراسية فعالة ومنظمة."},
    "中文": {"presenta":"Antonino 的 AI 呈现", "language":"语言", "headline":"写下你的书。<br>兼顾方法、品质与掌控。", "subtitle":"从想法到完整书稿：借助 AI 规划、写作和导出，同时始终保持掌控。", "bonus":"🎁 50 个免费积分。无需银行卡。", "start":"免费开始，获赠 50 积分", "login":"登录", "b1":"专业目录", "b1t":"用清晰、完整且灵活的章节和小节组织你的书。", "b2":"引导式写作", "b2t":"AI 逐章协助你保持内容连贯与质量。", "b3":"Word 和 PDF", "b3t":"将图书导出为 Word 或 PDF，方便审阅或出版。", "create":"你可以创作什么", "create_sub":"一款适合你出版项目的工具。", "c1":"指南与手册", "c1t":"以清晰、专业的方式讲解、教学并分享你的专长。", "c2":"食谱书", "c2t":"用良好的风格、目录和版式收集并整理你的食谱。", "c3":"小说、测验与备考", "c3t":"创作引人入胜的故事或有效且结构完善的学习材料。"},
}

# Tutta la parte descrittiva della home usa contenuti nativi nella lingua
# selezionata. Non effettua traduzioni con l'AI e non consuma crediti.
HOME_BODY_COPY = {
    "Italiano": {
        "community": "La nostra Community", "version": "Versione app",
        "body": """<div class='ss-section'><h2>Dall'idea al libro, con controllo reale</h2><p class='ss-muted'>Compila la sidebar, crea un indice studiato, sviluppa il testo e decidi tu ogni modifica.</p></div><div class='ss-priority-grid'><div class='ss-priority'><div class='ss-priority-icon'>🧭</div><b>Progetto su misura</b><p>Brief, pubblico, genere, stile e obiettivo guidano ogni fase del libro.</p><span class='ss-priority-tag'>SIDEBAR GUIDATA</span></div><div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>Indice studiato</b><p>Ricerca preliminare, struttura professionale, voto editoriale e correzioni mirate.</p><span class='ss-priority-tag'>STRUTTURA</span></div><div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>Scrittura controllabile</b><p>Genera una sezione, un capitolo o tutto il libro; correggi soltanto ciò che desideri.</p><span class='ss-priority-tag'>TESTO</span></div><div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>Qualità e originalità</b><p>Controlli su coerenza, completezza, fonti e possibili somiglianze prima dell'esportazione.</p><span class='ss-priority-tag'>REVISIONE</span></div></div><div class='ss-section'><h2>Tutto il progetto resta recuperabile</h2><p class='ss-muted'>Salva manualmente la sessione, esporta un CSV completo e riprendi il lavoro quando vuoi.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Importa ed esporta</b>CSV completo con sidebar, indice, testi, fonti e immagini associate.</div><div class='ss-benefit'><b>🔊 Anteprima e lettura vocale</b>Leggi, ascolta, metti in pausa e riprendi il manoscritto direttamente nel browser.</div><div class='ss-benefit'><b>📄 Word, PDF e KDP</b>Prepara il manoscritto per revisione, stampa o pubblicazione.</div></div><div class='ss-section'><h2>Domande frequenti</h2><p class='ss-muted'>Crediti solo per le elaborazioni IA; lettura, modifiche manuali, CSV ed export restano gratuiti. Il libro non viene mai pubblicato automaticamente.</p></div>""",
        "packages": "Pacchetti crediti chiari", "package_sub": "Scegli il pacchetto in base al tuo progetto. Le stime sono prudenti e includono margine per i controlli.", "credit_word": "crediti",
        "package_hints": ["Per un primo progetto completo.", "Per più guide o Test Prep.", "Per lavoro editoriale continuativo.", "Per cataloghi e uso professionale."],
    },
    "English": {
        "community": "Our Community", "version": "App version",
        "body": """<div class='ss-section'><h2>From idea to book, with real control</h2><p class='ss-muted'>Complete the sidebar, build a researched outline, develop the text, and decide every change yourself.</p></div><div class='ss-priority-grid'><div class='ss-priority'><div class='ss-priority-icon'>🧭</div><b>A tailored project</b><p>Your brief, audience, genre, style and goal guide every stage of the book.</p><span class='ss-priority-tag'>GUIDED SIDEBAR</span></div><div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>A researched outline</b><p>Preliminary research, professional structure, editorial scoring and targeted improvements.</p><span class='ss-priority-tag'>STRUCTURE</span></div><div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>Writing you control</b><p>Generate one section, a chapter or the whole book; revise only what you choose.</p><span class='ss-priority-tag'>WRITING</span></div><div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>Quality and originality</b><p>Checks for consistency, completeness, sources and possible similarities before export.</p><span class='ss-priority-tag'>REVIEW</span></div></div><div class='ss-section'><h2>Your whole project remains recoverable</h2><p class='ss-muted'>Save your session manually, export a complete CSV file and resume work whenever you wish.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Import and export</b>A complete CSV with sidebar, outline, text, sources and linked images.</div><div class='ss-benefit'><b>🔊 Preview and voice reader</b>Read, listen, pause and resume the manuscript directly in your browser.</div><div class='ss-benefit'><b>📄 Word, PDF and KDP</b>Prepare your manuscript for editing, printing or publishing.</div></div><div class='ss-section'><h2>Frequently asked questions</h2><p class='ss-muted'>Credits are used only for AI work; reading, manual edits, CSV and export remain free. Your book is never published automatically.</p></div>""",
        "packages": "Clear credit packages", "package_sub": "Choose a package for your project. Estimates are conservative and include room for checks.", "credit_word": "credits",
        "package_hints": ["For a first complete project.", "For several guides or Test Prep books.", "For ongoing editorial work.", "For catalogs and professional use."],
    },
    "Español": {
        "community": "Nuestra Comunidad", "version": "Versión de la app",
        "body": """<div class='ss-section'><h2>De la idea al libro, con control real</h2><p class='ss-muted'>Completa la barra lateral, crea un índice documentado, desarrolla el texto y decide cada cambio.</p></div><div class='ss-priority-grid'><div class='ss-priority'><div class='ss-priority-icon'>🧭</div><b>Proyecto a medida</b><p>El briefing, público, género, estilo y objetivo guían cada fase del libro.</p><span class='ss-priority-tag'>BARRA GUIADA</span></div><div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>Índice estudiado</b><p>Investigación previa, estructura profesional, evaluación editorial y mejoras específicas.</p><span class='ss-priority-tag'>ESTRUCTURA</span></div><div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>Escritura controlable</b><p>Genera una sección, un capítulo o todo el libro; revisa solo lo que elijas.</p><span class='ss-priority-tag'>TEXTO</span></div><div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>Calidad y originalidad</b><p>Controles de coherencia, integridad, fuentes y posibles similitudes antes de exportar.</p><span class='ss-priority-tag'>REVISIÓN</span></div></div><div class='ss-section'><h2>Todo tu proyecto se puede recuperar</h2><p class='ss-muted'>Guarda la sesión manualmente, exporta un CSV completo y retoma el trabajo cuando quieras.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Importar y exportar</b>CSV completo con barra lateral, índice, textos, fuentes e imágenes vinculadas.</div><div class='ss-benefit'><b>🔊 Vista previa y lector de voz</b>Lee, escucha, pausa y reanuda el manuscrito en el navegador.</div><div class='ss-benefit'><b>📄 Word, PDF y KDP</b>Prepara el manuscrito para revisión, impresión o publicación.</div></div><div class='ss-section'><h2>Preguntas frecuentes</h2><p class='ss-muted'>Los créditos solo se usan para elaboraciones con IA; lectura, edición manual, CSV y exportación son gratis. El libro nunca se publica automáticamente.</p></div>""",
        "packages": "Paquetes de créditos claros", "package_sub": "Elige un paquete según tu proyecto. Las estimaciones son prudentes e incluyen margen para controles.", "credit_word": "créditos",
        "package_hints": ["Para un primer proyecto completo.", "Para varias guías o Test Prep.", "Para trabajo editorial continuo.", "Para catálogos y uso profesional."],
    },
    "Français": {
        "community": "Notre communauté", "version": "Version de l’application",
        "body": """<div class='ss-section'><h2>De l’idée au livre, avec un vrai contrôle</h2><p class='ss-muted'>Remplissez la barre latérale, créez un plan documenté, développez le texte et décidez de chaque modification.</p></div><div class='ss-priority-grid'><div class='ss-priority'><div class='ss-priority-icon'>🧭</div><b>Projet sur mesure</b><p>Le brief, le public, le genre, le style et l’objectif guident chaque étape.</p><span class='ss-priority-tag'>BARRE GUIDÉE</span></div><div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>Plan étudié</b><p>Recherche préalable, structure professionnelle, évaluation éditoriale et améliorations ciblées.</p><span class='ss-priority-tag'>STRUCTURE</span></div><div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>Rédaction maîtrisée</b><p>Générez une section, un chapitre ou tout le livre; modifiez seulement ce que vous choisissez.</p><span class='ss-priority-tag'>TEXTE</span></div><div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>Qualité et originalité</b><p>Contrôles de cohérence, complétude, sources et similitudes possibles avant l’export.</p><span class='ss-priority-tag'>RÉVISION</span></div></div><div class='ss-section'><h2>Votre projet reste récupérable</h2><p class='ss-muted'>Sauvegardez la session manuellement, exportez un CSV complet et reprenez le travail quand vous le souhaitez.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Importer et exporter</b>CSV complet avec barre latérale, plan, textes, sources et images liées.</div><div class='ss-benefit'><b>🔊 Aperçu et lecteur vocal</b>Lisez, écoutez, mettez en pause et reprenez le manuscrit dans le navigateur.</div><div class='ss-benefit'><b>📄 Word, PDF et KDP</b>Préparez le manuscrit pour révision, impression ou publication.</div></div><div class='ss-section'><h2>Questions fréquentes</h2><p class='ss-muted'>Les crédits servent seulement aux travaux IA; lecture, modifications manuelles, CSV et export restent gratuits. Le livre n’est jamais publié automatiquement.</p></div>""",
        "packages": "Forfaits de crédits clairs", "package_sub": "Choisissez un forfait selon votre projet. Les estimations sont prudentes et incluent une marge pour les contrôles.", "credit_word": "crédits",
        "package_hints": ["Pour un premier projet complet.", "Pour plusieurs guides ou Test Prep.", "Pour un travail éditorial continu.", "Pour catalogues et usage professionnel."],
    },
    "Deutsch": {
        "community": "Unsere Community", "version": "App-Version",
        "body": """<div class='ss-section'><h2>Von der Idee zum Buch – mit echter Kontrolle</h2><p class='ss-muted'>Füllen Sie die Seitenleiste aus, erstellen Sie eine recherchierte Gliederung und entscheiden Sie über jede Änderung.</p></div><div class='ss-priority-grid'><div class='ss-priority'><div class='ss-priority-icon'>🧭</div><b>Maßgeschneidertes Projekt</b><p>Briefing, Zielgruppe, Genre, Stil und Ziel steuern jede Phase des Buchs.</p><span class='ss-priority-tag'>GEFÜHRTE SIDEBAR</span></div><div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>Durchdachte Gliederung</b><p>Vorabrecherche, professionelle Struktur, Bewertung und gezielte Verbesserungen.</p><span class='ss-priority-tag'>STRUKTUR</span></div><div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>Kontrollierbares Schreiben</b><p>Erstellen Sie einen Abschnitt, ein Kapitel oder das ganze Buch und ändern Sie nur Gewünschtes.</p><span class='ss-priority-tag'>TEXT</span></div><div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>Qualität und Originalität</b><p>Prüfungen auf Kohärenz, Vollständigkeit, Quellen und mögliche Ähnlichkeiten vor dem Export.</p><span class='ss-priority-tag'>PRÜFUNG</span></div></div><div class='ss-section'><h2>Ihr Projekt bleibt wiederherstellbar</h2><p class='ss-muted'>Speichern Sie die Sitzung manuell, exportieren Sie eine vollständige CSV-Datei und setzen Sie später fort.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Import und Export</b>Vollständige CSV mit Sidebar, Gliederung, Texten, Quellen und Bildern.</div><div class='ss-benefit'><b>🔊 Vorschau und Sprachleser</b>Lesen, hören, pausieren und fortsetzen direkt im Browser.</div><div class='ss-benefit'><b>📄 Word, PDF und KDP</b>Bereiten Sie das Manuskript für Überarbeitung, Druck oder Veröffentlichung vor.</div></div><div class='ss-section'><h2>Häufige Fragen</h2><p class='ss-muted'>Credits gelten nur für KI-Verarbeitungen; Lesen, manuelle Änderungen, CSV und Export bleiben kostenlos. Das Buch wird nie automatisch veröffentlicht.</p></div>""",
        "packages": "Klare Credit-Pakete", "package_sub": "Wählen Sie ein Paket für Ihr Projekt. Die Schätzungen sind vorsichtig und enthalten Spielraum für Prüfungen.", "credit_word": "Credits",
        "package_hints": ["Für ein erstes vollständiges Projekt.", "Für mehrere Ratgeber oder Test Prep.", "Für laufende Redaktionsarbeit.", "Für Kataloge und professionelle Nutzung."],
    },
    "Română": {
        "community": "Comunitatea noastră", "version": "Versiunea aplicației",
        "body": """<div class='ss-section'><h2>De la idee la carte, cu control real</h2><p class='ss-muted'>Completează bara laterală, creează un cuprins documentat, dezvoltă textul și decide fiecare modificare.</p></div><div class='ss-priority-grid'><div class='ss-priority'><div class='ss-priority-icon'>🧭</div><b>Proiect personalizat</b><p>Brief-ul, publicul, genul, stilul și obiectivul ghidează fiecare etapă.</p><span class='ss-priority-tag'>BARĂ GHIDATĂ</span></div><div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>Cuprins studiat</b><p>Cercetare preliminară, structură profesională, evaluare editorială și îmbunătățiri țintite.</p><span class='ss-priority-tag'>STRUCTURĂ</span></div><div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>Scriere controlabilă</b><p>Generează o secțiune, un capitol sau întreaga carte și modifică doar ce alegi.</p><span class='ss-priority-tag'>TEXT</span></div><div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>Calitate și originalitate</b><p>Verificări de coerență, completitudine, surse și similitudini înainte de export.</p><span class='ss-priority-tag'>REVIZUIRE</span></div></div><div class='ss-section'><h2>Proiectul tău rămâne recuperabil</h2><p class='ss-muted'>Salvează manual sesiunea, exportă un CSV complet și reia lucrul oricând.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Import și export</b>CSV complet cu bara laterală, cuprins, texte, surse și imagini.</div><div class='ss-benefit'><b>🔊 Previziualizare și cititor vocal</b>Citește, ascultă, întrerupe și reia manuscrisul în browser.</div><div class='ss-benefit'><b>📄 Word, PDF și KDP</b>Pregătește manuscrisul pentru revizie, tipar sau publicare.</div></div><div class='ss-section'><h2>Întrebări frecvente</h2><p class='ss-muted'>Creditele sunt folosite doar pentru prelucrări IA; citirea, modificările manuale, CSV și exportul rămân gratuite. Cartea nu se publică automat.</p></div>""",
        "packages": "Pachete de credite clare", "package_sub": "Alege pachetul pentru proiectul tău. Estimările sunt prudente și includ spațiu pentru verificări.", "credit_word": "credite",
        "package_hints": ["Pentru un prim proiect complet.", "Pentru mai multe ghiduri sau Test Prep.", "Pentru activitate editorială continuă.", "Pentru cataloage și utilizare profesională."],
    },
    "Русский": {
        "community": "Наше сообщество", "version": "Версия приложения",
        "body": """<div class='ss-section'><h2>От идеи до книги — с реальным контролем</h2><p class='ss-muted'>Заполните боковую панель, создайте продуманный план, развивайте текст и решайте каждое изменение.</p></div><div class='ss-priority-grid'><div class='ss-priority'><div class='ss-priority-icon'>🧭</div><b>Индивидуальный проект</b><p>Бриф, аудитория, жанр, стиль и цель направляют каждый этап книги.</p><span class='ss-priority-tag'>ПАНЕЛЬ</span></div><div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>Продуманный план</b><p>Предварительное исследование, профессиональная структура и целевые улучшения.</p><span class='ss-priority-tag'>СТРУКТУРА</span></div><div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>Управляемый текст</b><p>Создавайте раздел, главу или всю книгу и изменяйте только выбранное.</p><span class='ss-priority-tag'>ТЕКСТ</span></div><div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>Качество и оригинальность</b><p>Проверки связности, полноты, источников и возможных совпадений перед экспортом.</p><span class='ss-priority-tag'>ПРОВЕРКА</span></div></div><div class='ss-section'><h2>Проект можно восстановить</h2><p class='ss-muted'>Сохраняйте сессию вручную, экспортируйте полный CSV и продолжайте работу в любое время.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Импорт и экспорт</b>Полный CSV с панелью, планом, текстами, источниками и изображениями.</div><div class='ss-benefit'><b>🔊 Предпросмотр и чтение вслух</b>Читайте, слушайте, ставьте на паузу и продолжайте в браузере.</div><div class='ss-benefit'><b>📄 Word, PDF и KDP</b>Подготовьте рукопись к редактированию, печати или публикации.</div></div><div class='ss-section'><h2>Частые вопросы</h2><p class='ss-muted'>Кредиты используются только для ИИ; чтение, ручное редактирование, CSV и экспорт бесплатны. Книга никогда не публикуется автоматически.</p></div>""",
        "packages": "Понятные пакеты кредитов", "package_sub": "Выберите пакет для своего проекта. Оценки осторожны и включают запас на проверки.", "credit_word": "кредитов",
        "package_hints": ["Для первого полного проекта.", "Для нескольких руководств или Test Prep.", "Для постоянной редакционной работы.", "Для каталогов и профессионального использования."],
    },
    "العربية": {
        "community": "مجتمعنا", "version": "إصدار التطبيق",
        "body": """<div class='ss-section'><h2>من الفكرة إلى الكتاب، بتحكم حقيقي</h2><p class='ss-muted'>أكمل الشريط الجانبي، أنشئ فهرساً مدروساً، طوّر النص وقرر كل تعديل بنفسك.</p></div><div class='ss-priority-grid'><div class='ss-priority'><div class='ss-priority-icon'>🧭</div><b>مشروع مخصص</b><p>الملخص والجمهور والنوع والأسلوب والهدف توجه كل مرحلة من الكتاب.</p><span class='ss-priority-tag'>شريط موجه</span></div><div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>فهرس مدروس</b><p>بحث أولي وبنية احترافية وتقييم تحريري وتحسينات موجهة.</p><span class='ss-priority-tag'>البنية</span></div><div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>كتابة قابلة للتحكم</b><p>أنشئ قسماً أو فصلاً أو الكتاب كاملاً وعدّل فقط ما تختاره.</p><span class='ss-priority-tag'>النص</span></div><div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>الجودة والأصالة</b><p>فحوص للاتساق والاكتمال والمصادر والتشابهات المحتملة قبل التصدير.</p><span class='ss-priority-tag'>مراجعة</span></div></div><div class='ss-section'><h2>يمكن استعادة مشروعك دائماً</h2><p class='ss-muted'>احفظ الجلسة يدوياً وصدّر ملف CSV كاملاً واستأنف العمل متى شئت.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 استيراد وتصدير</b>CSV كامل للشريط الجانبي والفهرس والنصوص والمصادر والصور.</div><div class='ss-benefit'><b>🔊 معاينة وقارئ صوتي</b>اقرأ واستمع وأوقف واستأنف المخطوطة في المتصفح.</div><div class='ss-benefit'><b>📄 Word وPDF وKDP</b>جهّز المخطوطة للمراجعة أو الطباعة أو النشر.</div></div><div class='ss-section'><h2>أسئلة شائعة</h2><p class='ss-muted'>تُستخدم الأرصدة فقط لمعالجة الذكاء الاصطناعي؛ القراءة والتعديل اليدوي وCSV والتصدير مجانية. لا يُنشر الكتاب تلقائياً أبداً.</p></div>""",
        "packages": "باقات أرصدة واضحة", "package_sub": "اختر الباقة المناسبة لمشروعك. التقديرات حذرة وتشمل هامشاً للفحوص.", "credit_word": "رصيداً",
        "package_hints": ["لأول مشروع كامل.", "لأدلة أو Test Prep متعددة.", "لعمل تحريري مستمر.", "للكتالوجات والاستخدام الاحترافي."],
    },
    "中文": {
        "community": "我们的社区", "version": "应用版本",
        "body": """<div class='ss-section'><h2>从想法到图书，始终掌控</h2><p class='ss-muted'>填写侧边栏，创建经过研究的目录，发展文本，并由你决定每一项修改。</p></div><div class='ss-priority-grid'><div class='ss-priority'><div class='ss-priority-icon'>🧭</div><b>量身定制的项目</b><p>简介、读者、类型、风格和目标指导图书的每一步。</p><span class='ss-priority-tag'>引导侧边栏</span></div><div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>经过研究的目录</b><p>前期研究、专业结构、编辑评分和有针对性的改进。</p><span class='ss-priority-tag'>结构</span></div><div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>可控写作</b><p>生成一个小节、一章或整本书，只修改你选择的部分。</p><span class='ss-priority-tag'>文本</span></div><div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>质量与原创性</b><p>导出前检查连贯性、完整性、来源和可能的相似性。</p><span class='ss-priority-tag'>审校</span></div></div><div class='ss-section'><h2>你的项目始终可恢复</h2><p class='ss-muted'>手动保存会话，导出完整 CSV，并可随时继续工作。</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 导入和导出</b>完整 CSV，包含侧边栏、目录、文本、来源和关联图片。</div><div class='ss-benefit'><b>🔊 预览与语音阅读器</b>直接在浏览器中阅读、聆听、暂停和继续书稿。</div><div class='ss-benefit'><b>📄 Word、PDF 和 KDP</b>为编辑、印刷或出版准备书稿。</div></div><div class='ss-section'><h2>常见问题</h2><p class='ss-muted'>积分仅用于 AI 处理；阅读、手动编辑、CSV 和导出免费。图书绝不会自动发布。</p></div>""",
        "packages": "清晰的积分套餐", "package_sub": "根据你的项目选择套餐。估算较为谨慎，并包含检查余量。", "credit_word": "积分",
        "package_hints": ["完成第一个完整项目。", "制作多本指南或 Test Prep。", "持续进行编辑工作。", "目录与专业用途。"],
    },
}

# Slide animate di "Come funziona": (titolo, testo) per i 5 passaggi, più le
# etichette dei comandi. Le illustrazioni sono disegnate in CSS e non hanno
# testo, quindi valgono per tutte le lingue.
HOME_SLIDES = {
    "Italiano": {"etichetta": "Guarda come funziona", "prec": "Diapositiva precedente", "succ": "Diapositiva successiva", "vai": "Vai alla diapositiva", "slide": (
        ("Racconta la tua idea", "Scrivi l'idea o rispondi alla chat guidata: compila per te titolo, genere, obiettivo e trama."),
        ("Fonti e indice", "Il software cerca fonti affidabili e crea un indice professionale, che puoi correggere quando vuoi."),
        ("Scrittura guidata", "Scrivi una sezione alla volta o tutto il libro: l'AI ricorda personaggi, fatti e stile."),
        ("Controllo e anteprima", "Controlla coerenza, ripetizioni e originalità, e guarda il libro già impaginato."),
        ("Esporta e pubblica", "Scarica Word, PDF o CSV, pronti per la revisione o per Amazon KDP."),
    )},
    "English": {"etichetta": "See how it works", "prec": "Previous slide", "succ": "Next slide", "vai": "Go to slide", "slide": (
        ("Share your idea", "Type your idea or answer the guided chat: it fills in title, genre, goal and plot for you."),
        ("Sources and outline", "The software looks for reliable sources and builds a professional outline you can edit at any time."),
        ("Guided writing", "Write one section at a time or the whole book: the AI remembers characters, facts and style."),
        ("Check and preview", "Check coherence, repetitions and originality, and see the book already laid out."),
        ("Export and publish", "Download Word, PDF or CSV, ready for editing or for Amazon KDP."),
    )},
    "Español": {"etichetta": "Mira cómo funciona", "prec": "Diapositiva anterior", "succ": "Diapositiva siguiente", "vai": "Ir a la diapositiva", "slide": (
        ("Cuenta tu idea", "Escribe tu idea o responde al chat guiado: completa por ti título, género, objetivo y trama."),
        ("Fuentes e índice", "El software busca fuentes fiables y crea un índice profesional que puedes corregir cuando quieras."),
        ("Escritura guiada", "Escribe una sección cada vez o todo el libro: la IA recuerda personajes, hechos y estilo."),
        ("Control y vista previa", "Revisa coherencia, repeticiones y originalidad, y mira el libro ya maquetado."),
        ("Exporta y publica", "Descarga Word, PDF o CSV, listos para revisar o para Amazon KDP."),
    )},
    "Français": {"etichetta": "Voyez comment ça marche", "prec": "Diapositive précédente", "succ": "Diapositive suivante", "vai": "Aller à la diapositive", "slide": (
        ("Racontez votre idée", "Écrivez votre idée ou répondez au chat guidé : il remplit pour vous titre, genre, objectif et intrigue."),
        ("Sources et plan", "Le logiciel cherche des sources fiables et crée un plan professionnel, modifiable à tout moment."),
        ("Écriture guidée", "Rédigez une section à la fois ou tout le livre : l’IA retient personnages, faits et style."),
        ("Contrôle et aperçu", "Vérifiez cohérence, répétitions et originalité, et voyez le livre déjà mis en page."),
        ("Exportez et publiez", "Téléchargez Word, PDF ou CSV, prêts pour la relecture ou pour Amazon KDP."),
    )},
    "Deutsch": {"etichetta": "So funktioniert es", "prec": "Vorherige Folie", "succ": "Nächste Folie", "vai": "Zur Folie", "slide": (
        ("Erzählen Sie Ihre Idee", "Schreiben Sie Ihre Idee oder antworten Sie im geführten Chat: Titel, Genre, Ziel und Handlung werden für Sie ausgefüllt."),
        ("Quellen und Gliederung", "Die Software sucht verlässliche Quellen und erstellt eine professionelle Gliederung, die Sie jederzeit ändern können."),
        ("Geführtes Schreiben", "Schreiben Sie Abschnitt für Abschnitt oder das ganze Buch: Die KI merkt sich Figuren, Fakten und Stil."),
        ("Prüfung und Vorschau", "Prüfen Sie Stimmigkeit, Wiederholungen und Originalität und sehen Sie das fertig gesetzte Buch."),
        ("Exportieren und veröffentlichen", "Laden Sie Word, PDF oder CSV herunter, bereit für das Lektorat oder Amazon KDP."),
    )},
    "Română": {"etichetta": "Vezi cum funcționează", "prec": "Diapozitivul anterior", "succ": "Diapozitivul următor", "vai": "Mergi la diapozitivul", "slide": (
        ("Povestește-ți ideea", "Scrie ideea sau răspunde chatului ghidat: completează pentru tine titlul, genul, obiectivul și subiectul."),
        ("Surse și cuprins", "Programul caută surse de încredere și creează un cuprins profesionist, pe care îl poți corecta oricând."),
        ("Scriere ghidată", "Scrie câte o secțiune sau toată cartea: AI-ul ține minte personajele, faptele și stilul."),
        ("Control și previzualizare", "Verifică coerența, repetițiile și originalitatea și vezi cartea deja paginată."),
        ("Exportă și publică", "Descarcă Word, PDF sau CSV, gata pentru revizuire sau pentru Amazon KDP."),
    )},
    "Русский": {"etichetta": "Посмотрите, как это работает", "prec": "Предыдущий слайд", "succ": "Следующий слайд", "vai": "Перейти к слайду", "slide": (
        ("Расскажите идею", "Опишите идею или ответьте в управляемом чате: он заполнит за вас название, жанр, цель и сюжет."),
        ("Источники и оглавление", "Программа ищет надёжные источники и создаёт профессиональное оглавление, которое можно править в любой момент."),
        ("Управляемое письмо", "Пишите по разделу или всю книгу сразу: ИИ помнит персонажей, факты и стиль."),
        ("Проверка и просмотр", "Проверьте согласованность, повторы и оригинальность и посмотрите уже свёрстанную книгу."),
        ("Экспорт и публикация", "Скачайте Word, PDF или CSV — готовые для редактуры или Amazon KDP."),
    )},
    "العربية": {"etichetta": "شاهد كيف يعمل", "prec": "الشريحة السابقة", "succ": "الشريحة التالية", "vai": "انتقل إلى الشريحة", "slide": (
        ("احكِ فكرتك", "اكتب فكرتك أو أجب عن الدردشة الموجّهة: تملأ عنك العنوان والنوع والهدف والحبكة."),
        ("المصادر والفهرس", "يبحث البرنامج عن مصادر موثوقة وينشئ فهرساً احترافياً يمكنك تعديله في أي وقت."),
        ("كتابة موجّهة", "اكتب قسماً تلو الآخر أو الكتاب كله: يتذكر الذكاء الاصطناعي الشخصيات والوقائع والأسلوب."),
        ("المراجعة والمعاينة", "راجع الاتساق والتكرار والأصالة، وشاهد الكتاب منسقاً."),
        ("صدّر وانشر", "نزّل Word أو PDF أو CSV، جاهزة للمراجعة أو لـ Amazon KDP."),
    )},
    "中文": {"etichetta": "看看它如何运作", "prec": "上一张", "succ": "下一张", "vai": "前往第", "slide": (
        ("说出你的想法", "写下你的想法或回答引导式聊天：它会替你填写书名、类型、目标和情节。"),
        ("资料与目录", "软件会查找可靠资料并生成专业目录，你可以随时修改。"),
        ("引导式写作", "逐节写作或一次写完全书：AI 会记住人物、事实和风格。"),
        ("检查与预览", "检查一致性、重复和原创性，并查看已排版的书。"),
        ("导出与出版", "下载 Word、PDF 或 CSV，可直接审阅或用于 Amazon KDP。"),
    )},
}

# Illustrazioni delle 5 slide (solo forme e icone, nessun testo da tradurre).
HOME_SLIDE_SCENE = (
    "<div class='ss-scena ss-scena-idea'><i class='ss-bolla ss-bolla-u'></i><i class='ss-bolla ss-bolla-ai'></i>"
    "<i class='ss-bolla ss-bolla-u ss-corta'></i><i class='ss-bolla ss-bolla-ai ss-lunga'></i><span class='ss-scena-icona'>💬</span></div>",
    "<div class='ss-scena ss-scena-indice'><span class='ss-lente'>🔎</span><ul>"
    "<li><b>✓</b><i></i></li><li><b>✓</b><i></i></li><li><b>✓</b><i></i></li><li><b>✓</b><i></i></li></ul>"
    "<span class='ss-chip'>🌐</span><span class='ss-chip ss-chip-2'>📚</span></div>",
    "<div class='ss-scena ss-scena-scrivi'><div class='ss-foglio'><i></i><i></i><i></i><i></i><i></i></div>"
    "<div class='ss-barra'><span></span></div><span class='ss-penna'>✒️</span></div>",
    "<div class='ss-scena ss-scena-controllo'><div class='ss-foglio ss-foglio-libro'><i></i><i></i><i></i><i></i></div>"
    "<span class='ss-badge ss-badge-1'>✓</span><span class='ss-badge ss-badge-2'>✓</span><span class='ss-badge ss-badge-3'>✓</span></div>",
    "<div class='ss-scena ss-scena-esporta'><span class='ss-file ss-file-w'>W</span><span class='ss-file ss-file-p'>PDF</span>"
    "<span class='ss-file ss-file-c'>CSV</span><span class='ss-razzo'>🚀</span></div>",
)


HOME_PACKAGE_NAMES = {
    "Italiano": ("Base", "Creator", "Studio", "Professionale"),
    "English": ("Base", "Creator", "Studio", "Professional"),
    "Español": ("Base", "Creator", "Studio", "Profesional"),
    "Français": ("Base", "Creator", "Studio", "Professionnel"),
    "Deutsch": ("Basis", "Creator", "Studio", "Professionell"),
    "Română": ("Bază", "Creator", "Studio", "Profesional"),
    "Русский": ("Базовый", "Creator", "Studio", "Профессиональный"),
    "العربية": ("أساسي", "Creator", "Studio", "احترافي"),
    "中文": ("基础", "创作者", "工作室", "专业版"),
}

# FAQ complete della home. Non viene tradotta al volo: ogni lingua ha testi
# curati e coerenti con le funzioni effettivamente disponibili nel software.
HOME_FAQ_COPY = {
    "Italiano": ("Domande frequenti", "Le informazioni essenziali prima di iniziare.", [
        ("Come funzionano i crediti?", "I crediti servono solo per elaborazioni IA: indice, scrittura, rigenerazioni e controlli. Prima di un'azione a consumo vedi il preventivo. Se i crediti terminano, il lavoro già creato resta leggibile, modificabile ed esportabile."),
        ("I miei dati e il mio libro sono privati?", "Ogni account mantiene separati crediti e progetto. Il manoscritto non viene pubblicato automaticamente. Usa una password personale e conserva un CSV dei progetti importanti."),
        ("Come salvo, recupero o trasferisco un progetto?", "Premi SALVA SESSIONE per conservarlo nel tuo account. Dopo un nuovo accesso l'editor parte pulito: premi RIAPRI L'ULTIMO SALVATAGGIO solo quando vuoi riaprire il progetto. Il CSV conserva sidebar, indice, testi, fonti e immagini per backup o trasferimento."),
        ("A cosa servono Word e PDF e come ricevo assistenza?", "Il CSV ripristina il progetto modificabile; Word serve per la revisione editoriale e PDF per lettura, stampa o condivisione. Per assistenza usa CONTATTI nella sidebar oppure entra nella Community."),
    ]),
    "English": ("Frequently asked questions", "Essential information before you start.", [
        ("How do credits work?", "Credits are used only for AI work: outline creation, writing, rewrites and checks. You see an estimate before a paid action. If credits run out, existing work remains readable, editable and exportable."),
        ("Are my data and book private?", "Each account keeps credits and projects separate. Your manuscript is never published automatically. Use a personal password and keep a CSV copy of important projects."),
        ("How do I save, restore or move a project?", "Select SAVE SESSION to store it in your account. After a new login the editor starts empty: select REFRESH TO THE LATEST DRAFT only when you want to reopen it. CSV keeps the sidebar, outline, text, sources and images for backup or transfer."),
        ("What are Word and PDF for, and how do I get help?", "CSV restores the editable project; Word is for editorial revision and PDF for reading, printing or sharing. For help, use CONTACTS in the sidebar or join the Community."),
    ]),
    "Español": ("Preguntas frecuentes", "Información esencial antes de empezar.", [
        ("¿Cómo funcionan los créditos?", "Los créditos se usan solo para tareas de IA: índice, redacción, regeneraciones y controles. Verás una estimación antes de cada acción de pago. Si se terminan, el trabajo creado sigue siendo legible, editable y exportable."),
        ("¿Mis datos y mi libro son privados?", "Cada cuenta mantiene separados los créditos y los proyectos. El manuscrito nunca se publica automáticamente. Usa una contraseña personal y conserva un CSV de los proyectos importantes."),
        ("¿Cómo guardo, recupero o traslado un proyecto?", "Pulsa GUARDAR SESIÓN para conservarlo en tu cuenta. Tras un nuevo acceso el editor empieza vacío: pulsa ACTUALIZAR AL ÚLTIMO BORRADOR solo cuando quieras reabrirlo. El CSV guarda barra lateral, índice, textos, fuentes e imágenes."),
        ("¿Para qué sirven Word y PDF y cómo recibo ayuda?", "El CSV restaura el proyecto editable; Word sirve para revisión editorial y PDF para leer, imprimir o compartir. Para ayuda, usa CONTACTOS en la barra lateral o entra en la Comunidad."),
    ]),
    "Français": ("Questions fréquentes", "Les informations essentielles avant de commencer.", [
        ("Comment fonctionnent les crédits ?", "Les crédits sont utilisés seulement pour l'IA : plan, rédaction, réécritures et contrôles. Une estimation est affichée avant toute action payante. Si les crédits sont épuisés, le travail créé reste lisible, modifiable et exportable."),
        ("Mes données et mon livre sont-ils privés ?", "Chaque compte conserve séparément ses crédits et ses projets. Le manuscrit n'est jamais publié automatiquement. Utilisez un mot de passe personnel et gardez une copie CSV des projets importants."),
        ("Comment sauvegarder, restaurer ou déplacer un projet ?", "Choisissez SAUVEGARDER LA SESSION pour le conserver dans votre compte. Après une nouvelle connexion, l'éditeur démarre vide : choisissez ACTUALISER LA DERNIÈRE VERSION seulement pour le rouvrir. Le CSV contient la barre latérale, le plan, les textes, sources et images."),
        ("À quoi servent Word et PDF, et comment obtenir de l'aide ?", "Le CSV restaure le projet modifiable ; Word sert à la révision éditoriale et PDF à la lecture, l'impression ou au partage. Pour obtenir de l'aide, utilisez CONTACTS dans la barre latérale ou rejoignez la Community."),
    ]),
    "Deutsch": ("Häufige Fragen", "Die wichtigsten Informationen vor dem Start.", [
        ("Wie funktionieren Credits?", "Credits werden nur für KI-Arbeit genutzt: Inhaltsverzeichnis, Schreiben, Überarbeitungen und Prüfungen. Vor jeder kostenpflichtigen Aktion sehen Sie eine Schätzung. Bei fehlenden Credits bleibt vorhandene Arbeit lesbar, bearbeitbar und exportierbar."),
        ("Sind meine Daten und mein Buch privat?", "Jedes Konto hält Credits und Projekte getrennt. Das Manuskript wird nie automatisch veröffentlicht. Verwenden Sie ein persönliches Passwort und bewahren Sie eine CSV-Kopie wichtiger Projekte auf."),
        ("Wie speichere, stelle ich wieder her oder übertrage ein Projekt?", "Wählen Sie SITZUNG SPEICHERN, um es im Konto abzulegen. Nach einer neuen Anmeldung startet der Editor leer: wählen Sie LETZTEN ENTWURF LADEN nur zum erneuten Öffnen. CSV enthält Seitenleiste, Inhaltsverzeichnis, Texte, Quellen und Bilder."),
        ("Wofür sind Word und PDF gedacht und wie erhalte ich Hilfe?", "CSV stellt das bearbeitbare Projekt wieder her; Word dient der redaktionellen Überarbeitung und PDF dem Lesen, Drucken oder Teilen. Hilfe erhalten Sie über KONTAKTE in der Seitenleiste oder die Community."),
    ]),
    "Română": ("Întrebări frecvente", "Informațiile esențiale înainte de începere.", [
        ("Cum funcționează creditele?", "Creditele sunt folosite doar pentru IA: cuprins, redactare, rescrieri și verificări. Vezi o estimare înainte de fiecare acțiune cu plată. Dacă se termină, lucrarea creată rămâne lizibilă, editabilă și exportabilă."),
        ("Datele și cartea mea sunt private?", "Fiecare cont păstrează separat creditele și proiectele. Manuscrisul nu este publicat automat. Folosește o parolă personală și păstrează un CSV al proiectelor importante."),
        ("Cum salvez, restaurez sau mut un proiect?", "Apasă SALVEAZĂ SESIUNEA pentru a-l păstra în cont. După o autentificare nouă, editorul pornește gol: apasă REÎNCARCĂ ULTIMA VERSIUNE doar pentru a-l redeschide. CSV păstrează bara laterală, cuprinsul, textele, sursele și imaginile."),
        ("La ce folosesc Word și PDF și cum primesc ajutor?", "CSV restaurează proiectul editabil; Word este pentru revizie editorială, iar PDF pentru citire, tipărire sau distribuire. Pentru ajutor, folosește CONTACTE din bara laterală sau Community."),
    ]),
    "Русский": ("Частые вопросы", "Основная информация перед началом работы.", [
        ("Как работают кредиты?", "Кредиты используются только для работы ИИ: плана, написания, переработки и проверок. Перед платным действием показывается расчёт. Когда кредиты закончатся, созданная работа останется доступной для чтения, редактирования и экспорта."),
        ("Мои данные и книга конфиденциальны?", "У каждого аккаунта отдельно хранятся кредиты и проекты. Рукопись никогда не публикуется автоматически. Используйте личный пароль и храните CSV-копии важных проектов."),
        ("Как сохранить, восстановить или перенести проект?", "Нажмите СОХРАНИТЬ СЕССИЮ, чтобы сохранить проект в аккаунте. После нового входа редактор пуст: нажимайте ЗАГРУЗИТЬ ПОСЛЕДНЮЮ ВЕРСИЮ, только когда хотите открыть проект. CSV содержит панель, план, тексты, источники и изображения."),
        ("Для чего нужны Word и PDF и как получить помощь?", "CSV восстанавливает редактируемый проект; Word служит для редакторской правки, PDF — для чтения, печати или отправки. Для помощи используйте КОНТАКТЫ на боковой панели или Community."),
    ]),
    "العربية": ("الأسئلة الشائعة", "المعلومات الأساسية قبل البدء.", [
        ("كيف تعمل الأرصدة؟", "تُستخدم الأرصدة فقط لعمليات الذكاء الاصطناعي: الفهرس والكتابة وإعادة الصياغة والفحوص. سترى تقديراً قبل كل عملية مدفوعة. عند نفاد الأرصدة يبقى العمل الذي أنشأته قابلاً للقراءة والتعديل والتصدير."),
        ("هل بياناتي وكتابي خاصان؟", "يحتفظ كل حساب بأرصدة ومشروعات منفصلة. لا تُنشر المخطوطة تلقائياً أبداً. استخدم كلمة مرور شخصية واحتفظ بنسخة CSV من المشروعات المهمة."),
        ("كيف أحفظ مشروعاً أو أستعيده أو أنقله؟", "اضغط حفظ الجلسة للاحتفاظ به في حسابك. بعد تسجيل دخول جديد يبدأ المحرر فارغاً: اضغط تحديث إلى آخر مسودة فقط عندما تريد فتحه. يحفظ CSV الشريط الجانبي والفهرس والنصوص والمصادر والصور."),
        ("ما فائدة Word وPDF وكيف أحصل على المساعدة؟", "يعيد CSV المشروع القابل للتعديل؛ Word للمراجعة التحريرية وPDF للقراءة أو الطباعة أو المشاركة. للمساعدة استخدم جهات الاتصال في الشريط الجانبي أو Community."),
    ]),
    "中文": ("常见问题", "开始前需要了解的关键信息。", [
        ("积分如何使用？", "积分仅用于 AI 操作：目录、写作、重写和检查。每次付费操作前都会显示预估。积分用完后，已有内容仍可阅读、编辑和导出。"),
        ("我的数据和图书是否私密？", "每个账户的积分和项目彼此独立。书稿绝不会被自动发布。请使用个人密码，并保留重要项目的 CSV 副本。"),
        ("如何保存、恢复或转移项目？", "选择保存会话即可保存在账户中。重新登录后编辑器为空：仅在需要重新打开项目时选择加载最新草稿。CSV 保存侧边栏、目录、文本、来源和图片。"),
        ("Word 和 PDF 有什么用途，如何获得帮助？", "CSV 可恢复可编辑项目；Word 用于编辑修订，PDF 用于阅读、打印或分享。需要帮助时，请使用侧边栏中的联系人或 Community。"),
    ]),
}

# Sezioni editoriali estese della home. Mantengono la presentazione completa
# anche dopo la localizzazione: demo, destinatari, percorso, esempi, strumenti
# e archivio vengono mostrati nella lingua selezionata.
HOME_FAQ_EXTRA = {
    "Italiano": [
        ("Come vengono usate le fonti e come funziona il controllo copyright?", "Le fonti servono a studiare l'argomento e creare una mappa concettuale interna; il testo viene poi redatto in modo originale. I controlli di originalità segnalano possibili somiglianze e indicano le sezioni da rivedere, ma non sostituiscono una verifica legale."),
        ("Posso scrivere una sola parte del libro?", "Sì. Puoi generare una singola sezione, un capitolo, tutti i sottocapitoli oppure il libro completo. Puoi anche modificare manualmente un testo e rigenerare soltanto la parte che vuoi migliorare."),
        ("Cosa succede se un'operazione non riesce?", "Il software non elimina il lavoro già scritto. Per le azioni IA viene mostrato un preventivo; se una richiesta tecnica non parte o fallisce prima di produrre contenuto, i crediti vengono gestiti secondo l'esito dell'operazione."),
    ],
    "English": [
        ("How are sources used and how does copyright checking work?", "Sources are used to study a subject and build an internal concept map; the text is then written in an original way. Originality checks flag possible similarities and identify sections to review, but they are not legal advice."),
        ("Can I write only one part of the book?", "Yes. You can generate a single section, a chapter, all subsections or the whole book. You may also edit text manually and rewrite only the part you want to improve."),
        ("What happens if an operation does not succeed?", "The software does not remove work already written. AI actions show an estimate; if a technical request does not start or fails before producing content, credits are handled according to that operation's outcome."),
    ],
    "Español": [
        ("¿Cómo se usan las fuentes y cómo funciona el control de copyright?", "Las fuentes sirven para estudiar el tema y crear un mapa conceptual interno; después el texto se redacta de forma original. El control señala posibles similitudes y las secciones que conviene revisar, pero no sustituye una verificación legal."),
        ("¿Puedo escribir solo una parte del libro?", "Sí. Puedes generar una sección, un capítulo, todos los apartados o el libro completo. También puedes editar manualmente y regenerar solo la parte que quieras mejorar."),
        ("¿Qué ocurre si una operación no funciona?", "El software no elimina el trabajo ya escrito. Las acciones de IA muestran una estimación; si una solicitud técnica no empieza o falla antes de producir contenido, los créditos se gestionan según el resultado."),
    ],
    "Français": [
        ("Comment les sources et le contrôle du copyright sont-ils utilisés ?", "Les sources servent à étudier le sujet et à créer une carte conceptuelle interne ; le texte est ensuite rédigé de façon originale. Le contrôle signale des similitudes possibles et les sections à revoir, sans remplacer un avis juridique."),
        ("Puis-je écrire seulement une partie du livre ?", "Oui. Vous pouvez générer une section, un chapitre, tous les sous-chapitres ou le livre entier. Vous pouvez aussi modifier le texte manuellement et ne réécrire que la partie à améliorer."),
        ("Que se passe-t-il si une opération échoue ?", "Le logiciel ne supprime jamais le travail déjà écrit. Les actions IA affichent une estimation ; si une demande technique ne démarre pas ou échoue avant de produire du contenu, les crédits sont gérés selon son résultat."),
    ],
    "Deutsch": [
        ("Wie werden Quellen genutzt und wie funktioniert die Copyright-Prüfung?", "Quellen dienen zum Studium eines Themas und für eine interne Konzeptkarte; der Text wird anschließend eigenständig verfasst. Die Prüfung markiert mögliche Ähnlichkeiten und zu prüfende Abschnitte, ersetzt aber keine Rechtsberatung."),
        ("Kann ich nur einen Teil des Buches schreiben?", "Ja. Sie können einen einzelnen Abschnitt, ein Kapitel, alle Unterkapitel oder das ganze Buch erstellen. Sie können Text auch manuell ändern und nur den gewünschten Teil neu schreiben lassen."),
        ("Was geschieht, wenn eine Aktion nicht gelingt?", "Bereits geschriebene Arbeit wird nicht entfernt. KI-Aktionen zeigen eine Schätzung; falls eine technische Anfrage nicht startet oder vor der Inhaltserstellung scheitert, werden Credits entsprechend dem Ergebnis behandelt."),
    ],
    "Română": [
        ("Cum sunt folosite sursele și cum funcționează controlul de copyright?", "Sursele sunt folosite pentru studierea subiectului și pentru o hartă conceptuală internă; textul este apoi redactat original. Controlul semnalează posibile similitudini și secțiunile de revizuit, fără a înlocui consultanța juridică."),
        ("Pot scrie doar o parte a cărții?", "Da. Poți genera o secțiune, un capitol, toate subcapitolele sau întreaga carte. Poți modifica manual și regenera doar partea pe care vrei să o îmbunătățești."),
        ("Ce se întâmplă dacă o operațiune nu reușește?", "Software-ul nu elimină munca deja scrisă. Acțiunile IA afișează o estimare; dacă o cerere tehnică nu începe sau eșuează înainte de conținut, creditele sunt gestionate după rezultat."),
    ],
    "Русский": [
        ("Как используются источники и работает проверка авторских прав?", "Источники нужны для изучения темы и внутренней концептуальной карты; затем текст создаётся оригинально. Проверка отмечает возможные совпадения и разделы для просмотра, но не заменяет юридическую экспертизу."),
        ("Можно написать только часть книги?", "Да. Можно создать один раздел, главу, все подразделы или целую книгу. Можно вручную изменить текст и переработать только нужную часть."),
        ("Что будет, если операция не выполнится?", "Программа не удаляет уже написанную работу. Для ИИ-действий показывается расчёт; если технический запрос не запускается или завершается до создания содержания, кредиты обрабатываются по результату операции."),
    ],
    "العربية": [
        ("كيف تُستخدم المصادر وكيف يعمل فحص حقوق النشر؟", "تُستخدم المصادر لدراسة الموضوع وبناء خريطة مفاهيم داخلية، ثم يُكتب النص بصورة أصلية. يشير الفحص إلى التشابهات المحتملة والأقسام التي تحتاج مراجعة، لكنه ليس استشارة قانونية."),
        ("هل يمكنني كتابة جزء واحد فقط من الكتاب؟", "نعم. يمكنك إنشاء قسم واحد أو فصل أو كل الأقسام الفرعية أو الكتاب كاملاً. ويمكنك تعديل النص يدوياً وإعادة إنشاء الجزء الذي تريد تحسينه فقط."),
        ("ماذا يحدث إذا لم تنجح عملية؟", "لا يحذف البرنامج العمل المكتوب سابقاً. تعرض عمليات الذكاء الاصطناعي تقديراً؛ وإذا لم يبدأ طلب تقني أو فشل قبل إنتاج المحتوى، تُدار الأرصدة بحسب النتيجة."),
    ],
    "中文": [
        ("来源如何使用，版权检查如何运作？", "来源用于研究主题并创建内部概念图，之后会以原创方式撰写文本。检查会标记可能的相似内容和需要复核的小节，但不构成法律意见。"),
        ("我可以只写图书的一部分吗？", "可以。你可以生成单个小节、一章、全部子章节或整本书。也可以手动修改文本，仅重新生成希望改进的部分。"),
        ("如果某项操作失败会怎样？", "软件不会删除已经写好的内容。AI 操作会显示预估；如果技术请求未启动或在生成内容前失败，积分会根据该操作的结果处理。"),
    ],
}

HOME_RICH_COPY = {
    "Italiano": """<div class='ss-section'><h2>Da un'idea a un libro: un esempio concreto</h2><p class='ss-muted'>La sidebar diventa indice, poi un manoscritto modificabile: ogni passaggio resta visibile e sotto il tuo controllo.</p></div><div class='ss-proof'><div class='ss-proof-top'><b>Demo di un progetto editoriale</b><span class='ss-proof-label'>ESEMPIO</span></div><div class='ss-proof-grid'><div class='ss-proof-index'><b>1. SIDEBAR COMPILATA</b><span><strong>Titolo:</strong> Yoga per il benessere</span><span><strong>Genere:</strong> Meditazione / Mindfulness</span><span><strong>Obiettivo:</strong> creare una pratica quotidiana</span><span class='active'>2. INDICE: capitoli e sottocapitoli ordinati</span></div><div class='ss-proof-page'><small>3. MANOSCRITTO GENERATO E MODIFICABILE</small><h3>Creare una routine che dura</h3><p>Correggi, rigenera una sola parte, ascolta e verifica la coerenza prima dell'esportazione.</p><div class='ss-proof-lines'><i></i><i></i><i></i></div></div></div></div><div class='ss-section'><h2>Per chi è Scrittore Site</h2><p class='ss-muted'>Non serve esperienza tecnica: scegli il punto da cui vuoi partire.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>🌱 Autori esordienti</strong>Trasforma un'idea in una struttura ordinata e modificabile.</div><div class='ss-step'><strong>🛠️ Professionisti e formatori</strong>Organizza competenze e procedure in manuali, guide e percorsi didattici.</div><div class='ss-step'><strong>🎓 Docenti e Test Prep</strong>Crea teoria, quiz, simulazioni e soluzioni commentate mantenendo il controllo.</div></div><div class='ss-section'><h2>Come funziona</h2><p class='ss-muted'>Un percorso semplice, senza perdere il controllo editoriale.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>1. Definisci il progetto</strong>Titolo, lingua, pubblico, genere, obiettivo e approfondimenti.</div><div class='ss-step'><strong>2. Crea e migliora</strong>Genera l'indice, valutalo e sviluppa sezioni, capitoli o libro completo.</div><div class='ss-step'><strong>3. Controlla e salva</strong>Anteprima, lettore vocale, verifiche, salvataggio volontario e export.</div></div><div class='ss-section'><h2>Esempi di progetti</h2><p class='ss-muted'>Titolo, tono e contenuti restano sempre scelti da te.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>🧘 Benessere</b>Guide su yoga, mindfulness e abitudini quotidiane.</div><div class='ss-benefit'><b>🧪 Manuali tecnici</b>Procedure, esempi, controlli e avvertenze.</div><div class='ss-benefit'><b>📚 Test Prep</b>Teoria, quiz, simulazioni e soluzioni separate.</div><div class='ss-benefit'><b>✨ Narrativa</b>Personaggi, conflitto e conclusione coerente.</div></div><div class='ss-section'><h2>Tutte le funzioni, senza complessità</h2><p class='ss-muted'>Strumenti concreti per progettare, scrivere, revisionare, ascoltare e preparare il manoscritto.</p></div><div class='ss-priority-grid'><div class='ss-feature-group'><h3>🧭 Progetta</h3><p><strong>Brief, fonti e indice</strong><br>Sidebar guidata, dossier delle fonti e indice professionale con voto e rigenerazione.</p></div><div class='ss-feature-group'><h3>✍️ Scrivi e modifica</h3><p><strong>Sezione, capitolo o libro</strong><br>Rigenerazione mirata, quiz, ricette, Test Prep e ricerca/sostituzione globale.</p></div><div class='ss-feature-group'><h3>🔎 Controlla e pubblica</h3><p><strong>Qualità e originalità</strong><br>Coerenza, fatti, copyright, anteprima vocale, Word, PDF e formattazione KDP.</p></div></div><div class='ss-section'><h2>Importa / Esporta: il progetto è sempre nelle tue mani</h2><p class='ss-muted'>CSV salva e ripristina il progetto completo, mentre Word e PDF servono per revisione e lettura.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📥 Esporta CSV completo</b>Sidebar, indice, testi, fonti e immagini in una copia portabile.</div><div class='ss-benefit'><b>📤 Importa e riprendi</b>Riapri un CSV di Scrittore Site e controlla il risultato prima di salvare.</div><div class='ss-benefit'><b>💾 Salva quando vuoi</b>Il progetto viene conservato solo quando premi SALVA SESSIONE.</div></div><div class='ss-section'><h2>Crediti chiari, controllo totale</h2></div><div class='ss-credit-note'>I crediti vengono usati solo per le elaborazioni IA. Le funzioni gratuite includono lettura, modifiche manuali, CSV, Word e PDF.</div><div class='ss-trust'>Il libro non viene mai pubblicato automaticamente: decidi sempre tu cosa modificare, esportare o pubblicare.</div>""",
    "English": """<div class='ss-section'><h2>From an idea to a book: a real example</h2><p class='ss-muted'>The sidebar becomes an outline, then an editable manuscript: every step remains visible and under your control.</p></div><div class='ss-proof'><div class='ss-proof-top'><b>Editorial project demo</b><span class='ss-proof-label'>EXAMPLE</span></div><div class='ss-proof-grid'><div class='ss-proof-index'><b>1. COMPLETED SIDEBAR</b><span><strong>Title:</strong> Yoga for wellbeing</span><span><strong>Genre:</strong> Meditation / Mindfulness</span><span><strong>Goal:</strong> build a daily practice</span><span class='active'>2. OUTLINE: ordered chapters and sections</span></div><div class='ss-proof-page'><small>3. GENERATED, EDITABLE MANUSCRIPT</small><h3>Building a lasting routine</h3><p>Revise, rewrite one part, listen and check consistency before exporting.</p><div class='ss-proof-lines'><i></i><i></i><i></i></div></div></div></div><div class='ss-section'><h2>Who Scrittore Site is for</h2><p class='ss-muted'>No technical experience is required: choose your starting point.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>🌱 First-time authors</strong>Turn an idea into an organized, editable structure.</div><div class='ss-step'><strong>🛠️ Professionals and trainers</strong>Organize expertise and procedures into manuals, guides and learning paths.</div><div class='ss-step'><strong>🎓 Teachers and Test Prep creators</strong>Create theory, quizzes, simulations and explained answers while staying in control.</div></div><div class='ss-section'><h2>How it works</h2><p class='ss-muted'>A straightforward path without giving up editorial control.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>1. Define the project</strong>Title, language, audience, genre, goal and depth.</div><div class='ss-step'><strong>2. Create and improve</strong>Generate and assess the outline, then develop sections, chapters or the whole book.</div><div class='ss-step'><strong>3. Review and save</strong>Preview, voice reader, checks, voluntary saving and export.</div></div><div class='ss-section'><h2>Project examples</h2><p class='ss-muted'>You always choose the title, voice and content.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>🧘 Wellbeing</b>Guides about yoga, mindfulness and daily habits.</div><div class='ss-benefit'><b>🧪 Technical manuals</b>Procedures, examples, checks and warnings.</div><div class='ss-benefit'><b>📚 Test Prep</b>Theory, quizzes, simulations and separate answers.</div><div class='ss-benefit'><b>✨ Fiction</b>Characters, conflict and a coherent ending.</div></div><div class='ss-section'><h2>All the features, without complexity</h2><p class='ss-muted'>Practical tools to plan, write, revise, listen to and prepare a manuscript.</p></div><div class='ss-priority-grid'><div class='ss-feature-group'><h3>🧭 Plan</h3><p><strong>Brief, sources and outline</strong><br>Guided sidebar, source dossier and professional outline with score and rewrite.</p></div><div class='ss-feature-group'><h3>✍️ Write and edit</h3><p><strong>Section, chapter or book</strong><br>Targeted rewriting, quizzes, recipes, Test Prep and global search/replace.</p></div><div class='ss-feature-group'><h3>🔎 Review and publish</h3><p><strong>Quality and originality</strong><br>Consistency, facts, copyright, voice preview, Word, PDF and KDP formatting.</p></div></div><div class='ss-section'><h2>Import / Export: your project stays in your hands</h2><p class='ss-muted'>CSV saves and restores the complete project; Word and PDF are for revision and reading.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📥 Export a complete CSV</b>Sidebar, outline, text, sources and images in a portable copy.</div><div class='ss-benefit'><b>📤 Import and resume</b>Open a Scrittore Site CSV and review it before saving.</div><div class='ss-benefit'><b>💾 Save when you choose</b>The project is stored only when you select SAVE SESSION.</div></div><div class='ss-section'><h2>Clear credits, total control</h2></div><div class='ss-credit-note'>Credits are used only for AI work. Reading, manual edits, CSV, Word and PDF remain free.</div><div class='ss-trust'>Your book is never published automatically: you always decide what to revise, export or publish.</div>""",
}

HOME_RICH_COPY.update({
    "Español": """<div class='ss-section'><h2>De una idea a un libro: un ejemplo real</h2><p class='ss-muted'>La barra lateral se convierte en índice y después en un manuscrito editable: cada paso está visible y bajo tu control.</p></div><div class='ss-proof'><div class='ss-proof-top'><b>Demo de proyecto editorial</b><span class='ss-proof-label'>EJEMPLO</span></div><div class='ss-proof-grid'><div class='ss-proof-index'><b>1. BARRA LATERAL COMPLETADA</b><span><strong>Título:</strong> Yoga para el bienestar</span><span><strong>Género:</strong> Meditación / Mindfulness</span><span class='active'>2. ÍNDICE: capítulos y secciones ordenados</span></div><div class='ss-proof-page'><small>3. MANUSCRITO EDITABLE</small><h3>Crear una rutina duradera</h3><p>Corrige, regenera una parte, escucha y verifica antes de exportar.</p><div class='ss-proof-lines'><i></i><i></i><i></i></div></div></div></div><div class='ss-section'><h2>Para quién es Scrittore Site</h2><p class='ss-muted'>No necesitas experiencia técnica.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>🌱 Autores principiantes</strong>Convierte una idea en una estructura editable.</div><div class='ss-step'><strong>🛠️ Profesionales y formadores</strong>Organiza conocimientos y procedimientos en guías y manuales.</div><div class='ss-step'><strong>🎓 Docentes y Test Prep</strong>Crea teoría, cuestionarios, simulaciones y soluciones.</div></div><div class='ss-section'><h2>Cómo funciona</h2><p class='ss-muted'>Define el proyecto, crea y mejora el contenido, después revísalo, guárdalo y expórtalo.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>1. Define</strong>Título, idioma, público, género y objetivo.</div><div class='ss-step'><strong>2. Crea</strong>Índice, secciones, capítulos o libro completo.</div><div class='ss-step'><strong>3. Controla</strong>Vista previa, lector de voz, verificaciones y exportación.</div></div><div class='ss-section'><h2>Ejemplos y herramientas</h2><p class='ss-muted'>Bienestar, manuales técnicos, Test Prep y narrativa. Incluye fuentes, índice, escritura, controles de coherencia y originalidad, búsqueda global, voz, Word, PDF y KDP.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Importar y exportar</b>CSV completo con barra lateral, índice, textos, fuentes e imágenes.</div><div class='ss-benefit'><b>💾 Guardado voluntario</b>El proyecto se guarda solo al pulsar GUARDAR SESIÓN.</div><div class='ss-benefit'><b>📄 Word, PDF y KDP</b>Prepara el manuscrito para revisión, lectura, impresión o publicación.</div></div><div class='ss-credit-note'>Los créditos se usan solo para acciones de IA. Lectura, cambios manuales, CSV, Word y PDF son gratuitos.</div><div class='ss-trust'>Tu libro nunca se publica automáticamente: tú decides qué modificar, exportar o publicar.</div>""",
    "Français": """<div class='ss-section'><h2>De l'idée au livre : un exemple concret</h2><p class='ss-muted'>La barre latérale devient un plan, puis un manuscrit modifiable : chaque étape reste visible et sous votre contrôle.</p></div><div class='ss-proof'><div class='ss-proof-top'><b>Démo d'un projet éditorial</b><span class='ss-proof-label'>EXEMPLE</span></div><div class='ss-proof-grid'><div class='ss-proof-index'><b>1. BARRE LATÉRALE REMPLIE</b><span><strong>Titre :</strong> Yoga pour le bien-être</span><span><strong>Genre :</strong> Méditation / Mindfulness</span><span class='active'>2. PLAN : chapitres et sections ordonnés</span></div><div class='ss-proof-page'><small>3. MANUSCRIT MODIFIABLE</small><h3>Créer une routine durable</h3><p>Corrigez, réécrivez une partie, écoutez et vérifiez avant l'export.</p><div class='ss-proof-lines'><i></i><i></i><i></i></div></div></div></div><div class='ss-section'><h2>À qui s'adresse Scrittore Site</h2><p class='ss-muted'>Aucune expérience technique n'est nécessaire.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>🌱 Nouveaux auteurs</strong>Transformez une idée en structure modifiable.</div><div class='ss-step'><strong>🛠️ Professionnels et formateurs</strong>Organisez compétences et procédures en guides et manuels.</div><div class='ss-step'><strong>🎓 Enseignants et Test Prep</strong>Créez théorie, quiz, simulations et corrigés.</div></div><div class='ss-section'><h2>Comment cela fonctionne</h2><p class='ss-muted'>Définissez le projet, créez et améliorez le contenu, puis contrôlez, sauvegardez et exportez.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>1. Définir</strong>Titre, langue, public, genre et objectif.</div><div class='ss-step'><strong>2. Créer</strong>Plan, sections, chapitres ou livre complet.</div><div class='ss-step'><strong>3. Contrôler</strong>Aperçu, lecteur vocal, vérifications et export.</div></div><div class='ss-section'><h2>Exemples et outils</h2><p class='ss-muted'>Bien-être, manuels techniques, Test Prep et fiction. Sources, plan, rédaction, cohérence, originalité, recherche globale, voix, Word, PDF et KDP.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Importer et exporter</b>CSV complet avec barre latérale, plan, textes, sources et images.</div><div class='ss-benefit'><b>💾 Sauvegarde volontaire</b>Le projet est enregistré seulement avec SAUVEGARDER LA SESSION.</div><div class='ss-benefit'><b>📄 Word, PDF et KDP</b>Préparez le manuscrit pour relecture, lecture, impression ou publication.</div></div><div class='ss-credit-note'>Les crédits servent seulement aux actions IA. Lecture, modifications manuelles, CSV, Word et PDF sont gratuits.</div><div class='ss-trust'>Votre livre n'est jamais publié automatiquement : vous décidez quoi modifier, exporter ou publier.</div>""",
    "Deutsch": """<div class='ss-section'><h2>Von der Idee zum Buch: ein konkretes Beispiel</h2><p class='ss-muted'>Die Seitenleiste wird zur Gliederung und dann zum bearbeitbaren Manuskript: jeder Schritt bleibt sichtbar und unter Ihrer Kontrolle.</p></div><div class='ss-proof'><div class='ss-proof-top'><b>Demo eines redaktionellen Projekts</b><span class='ss-proof-label'>BEISPIEL</span></div><div class='ss-proof-grid'><div class='ss-proof-index'><b>1. AUSGEFÜLLTE SEITENLEISTE</b><span><strong>Titel:</strong> Yoga für Wohlbefinden</span><span><strong>Genre:</strong> Meditation / Achtsamkeit</span><span class='active'>2. GLIEDERUNG: geordnete Kapitel und Abschnitte</span></div><div class='ss-proof-page'><small>3. BEARBEITBARES MANUSKRIPT</small><h3>Eine dauerhafte Routine schaffen</h3><p>Korrigieren, einen Teil neu schreiben, anhören und vor dem Export prüfen.</p><div class='ss-proof-lines'><i></i><i></i><i></i></div></div></div></div><div class='ss-section'><h2>Für wen ist Scrittore Site</h2><p class='ss-muted'>Technische Erfahrung ist nicht erforderlich.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>🌱 Neue Autoren</strong>Verwandeln Sie eine Idee in eine bearbeitbare Struktur.</div><div class='ss-step'><strong>🛠️ Fachleute und Trainer</strong>Ordnen Sie Wissen und Verfahren in Leitfäden und Handbüchern.</div><div class='ss-step'><strong>🎓 Lehrende und Test Prep</strong>Erstellen Sie Theorie, Quiz, Simulationen und Lösungen.</div></div><div class='ss-section'><h2>So funktioniert es</h2><p class='ss-muted'>Projekt definieren, Inhalte erstellen und verbessern, dann prüfen, speichern und exportieren.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>1. Definieren</strong>Titel, Sprache, Zielgruppe, Genre und Ziel.</div><div class='ss-step'><strong>2. Erstellen</strong>Gliederung, Abschnitte, Kapitel oder ganzes Buch.</div><div class='ss-step'><strong>3. Prüfen</strong>Vorschau, Sprachleser, Kontrollen und Export.</div></div><div class='ss-section'><h2>Beispiele und Werkzeuge</h2><p class='ss-muted'>Wellbeing, technische Handbücher, Test Prep und Belletristik. Quellen, Gliederung, Schreiben, Konsistenz, Originalität, globale Suche, Stimme, Word, PDF und KDP.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Import und Export</b>Vollständiges CSV mit Seitenleiste, Gliederung, Texten, Quellen und Bildern.</div><div class='ss-benefit'><b>💾 Freiwillig speichern</b>Das Projekt wird nur mit SITZUNG SPEICHERN abgelegt.</div><div class='ss-benefit'><b>📄 Word, PDF und KDP</b>Bereiten Sie das Manuskript für Überarbeitung, Lesen, Druck oder Veröffentlichung vor.</div></div><div class='ss-credit-note'>Credits gelten nur für KI-Aktionen. Lesen, manuelle Änderungen, CSV, Word und PDF sind kostenlos.</div><div class='ss-trust'>Ihr Buch wird nie automatisch veröffentlicht: Sie entscheiden über Änderung, Export oder Veröffentlichung.</div>""",
    "Română": """<div class='ss-section'><h2>De la idee la carte: un exemplu concret</h2><p class='ss-muted'>Bara laterală devine cuprins, apoi manuscris editabil: fiecare pas rămâne vizibil și sub controlul tău.</p></div><div class='ss-proof'><div class='ss-proof-top'><b>Demonstrație de proiect editorial</b><span class='ss-proof-label'>EXEMPLU</span></div><div class='ss-proof-grid'><div class='ss-proof-index'><b>1. BARĂ LATERALĂ COMPLETATĂ</b><span><strong>Titlu:</strong> Yoga pentru bunăstare</span><span><strong>Gen:</strong> Meditație / Mindfulness</span><span class='active'>2. CUPRINS: capitole și secțiuni ordonate</span></div><div class='ss-proof-page'><small>3. MANUSCRIS EDITABIL</small><h3>O rutină care durează</h3><p>Corectează, rescrie o parte, ascultă și verifică înainte de export.</p><div class='ss-proof-lines'><i></i><i></i><i></i></div></div></div></div><div class='ss-section'><h2>Pentru cine este Scrittore Site</h2><p class='ss-muted'>Nu ai nevoie de experiență tehnică.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>🌱 Autori începători</strong>Transformă o idee într-o structură editabilă.</div><div class='ss-step'><strong>🛠️ Profesioniști și formatori</strong>Organizează cunoștințe și proceduri în ghiduri și manuale.</div><div class='ss-step'><strong>🎓 Profesori și Test Prep</strong>Creează teorie, quiz-uri, simulări și soluții.</div></div><div class='ss-section'><h2>Cum funcționează</h2><p class='ss-muted'>Definește proiectul, creează și îmbunătățește conținutul, apoi verifică, salvează și exportă.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>1. Definește</strong>Titlu, limbă, public, gen și obiectiv.</div><div class='ss-step'><strong>2. Creează</strong>Cuprins, secțiuni, capitole sau carte completă.</div><div class='ss-step'><strong>3. Verifică</strong>Previzualizare, cititor vocal, controale și export.</div></div><div class='ss-section'><h2>Exemple și instrumente</h2><p class='ss-muted'>Bunăstare, manuale tehnice, Test Prep și ficțiune. Surse, cuprins, scriere, coerență, originalitate, căutare globală, voce, Word, PDF și KDP.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Import și export</b>CSV complet cu bară laterală, cuprins, texte, surse și imagini.</div><div class='ss-benefit'><b>💾 Salvare voluntară</b>Proiectul se salvează doar cu SALVEAZĂ SESIUNEA.</div><div class='ss-benefit'><b>📄 Word, PDF și KDP</b>Pregătește manuscrisul pentru revizie, citire, tipărire sau publicare.</div></div><div class='ss-credit-note'>Creditele sunt folosite doar pentru acțiuni IA. Citirea, modificările manuale, CSV, Word și PDF sunt gratuite.</div><div class='ss-trust'>Cartea nu se publică automat: tu decizi ce modifici, exporți sau publici.</div>""",
})

HOME_RICH_COPY.update({
    "Русский": """<div class='ss-section'><h2>От идеи к книге: реальный пример</h2><p class='ss-muted'>Боковая панель превращается в план, а затем в редактируемую рукопись: каждый этап виден и остаётся под вашим контролем.</p></div><div class='ss-proof'><div class='ss-proof-top'><b>Демо редакционного проекта</b><span class='ss-proof-label'>ПРИМЕР</span></div><div class='ss-proof-grid'><div class='ss-proof-index'><b>1. ЗАПОЛНЕННАЯ ПАНЕЛЬ</b><span><strong>Название:</strong> Йога для благополучия</span><span><strong>Жанр:</strong> Медитация / Mindfulness</span><span class='active'>2. ПЛАН: главы и разделы упорядочены</span></div><div class='ss-proof-page'><small>3. РЕДАКТИРУЕМАЯ РУКОПИСЬ</small><h3>Создание устойчивой практики</h3><p>Исправляйте, переписывайте часть текста, слушайте и проверяйте до экспорта.</p><div class='ss-proof-lines'><i></i><i></i><i></i></div></div></div></div><div class='ss-section'><h2>Для кого Scrittore Site</h2><p class='ss-muted'>Технический опыт не требуется.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>🌱 Начинающие авторы</strong>Превращайте идею в редактируемую структуру.</div><div class='ss-step'><strong>🛠️ Специалисты и преподаватели</strong>Организуйте знания и процедуры в руководства и пособия.</div><div class='ss-step'><strong>🎓 Преподаватели и Test Prep</strong>Создавайте теорию, тесты, симуляции и решения.</div></div><div class='ss-section'><h2>Как это работает</h2><p class='ss-muted'>Определите проект, создайте и улучшите содержание, затем проверьте, сохраните и экспортируйте.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>1. Определите</strong>Название, язык, аудиторию, жанр и цель.</div><div class='ss-step'><strong>2. Создайте</strong>План, разделы, главы или всю книгу.</div><div class='ss-step'><strong>3. Проверьте</strong>Предпросмотр, голосовое чтение, проверки и экспорт.</div></div><div class='ss-section'><h2>Примеры и инструменты</h2><p class='ss-muted'>Благополучие, технические руководства, Test Prep и художественная литература. Источники, план, написание, связность, оригинальность, глобальный поиск, голос, Word, PDF и KDP.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 Импорт и экспорт</b>Полный CSV с панелью, планом, текстами, источниками и изображениями.</div><div class='ss-benefit'><b>💾 Сохранение по выбору</b>Проект сохраняется только после нажатия СОХРАНИТЬ СЕССИЮ.</div><div class='ss-benefit'><b>📄 Word, PDF и KDP</b>Подготовьте рукопись к правке, чтению, печати или публикации.</div></div><div class='ss-credit-note'>Кредиты используются только для действий ИИ. Чтение, ручная правка, CSV, Word и PDF бесплатны.</div><div class='ss-trust'>Книга никогда не публикуется автоматически: вы сами решаете, что изменить, экспортировать или опубликовать.</div>""",
    "العربية": """<div class='ss-section'><h2>من الفكرة إلى الكتاب: مثال واقعي</h2><p class='ss-muted'>يتحول الشريط الجانبي إلى فهرس ثم إلى مخطوطة قابلة للتعديل: كل خطوة مرئية وتبقى تحت تحكمك.</p></div><div class='ss-proof'><div class='ss-proof-top'><b>عرض مشروع تحريري</b><span class='ss-proof-label'>مثال</span></div><div class='ss-proof-grid'><div class='ss-proof-index'><b>1. الشريط الجانبي مكتمل</b><span><strong>العنوان:</strong> اليوغا للعافية</span><span><strong>النوع:</strong> التأمل / اليقظة</span><span class='active'>2. الفهرس: فصول وأقسام مرتبة</span></div><div class='ss-proof-page'><small>3. مخطوطة قابلة للتعديل</small><h3>إنشاء ممارسة مستمرة</h3><p>صحح وأعد كتابة جزء واستمع وتحقق قبل التصدير.</p><div class='ss-proof-lines'><i></i><i></i><i></i></div></div></div></div><div class='ss-section'><h2>لمن يناسب Scrittore Site</h2><p class='ss-muted'>لا تحتاج إلى خبرة تقنية.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>🌱 مؤلفون مبتدئون</strong>حوّل الفكرة إلى بنية قابلة للتعديل.</div><div class='ss-step'><strong>🛠️ مهنيون ومدربون</strong>نظّم الخبرات والإجراءات في أدلة وكتيبات.</div><div class='ss-step'><strong>🎓 معلمون وTest Prep</strong>أنشئ نظرية واختبارات ومحاكاة وحلولاً.</div></div><div class='ss-section'><h2>كيف يعمل</h2><p class='ss-muted'>حدد المشروع وأنشئ المحتوى وحسّنه، ثم راجعه واحفظه وصدّره.</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>1. حدّد</strong>العنوان واللغة والجمهور والنوع والهدف.</div><div class='ss-step'><strong>2. أنشئ</strong>الفهرس أو الأقسام أو الفصول أو الكتاب كاملاً.</div><div class='ss-step'><strong>3. تحقّق</strong>المعاينة والقارئ الصوتي والفحوص والتصدير.</div></div><div class='ss-section'><h2>أمثلة وأدوات</h2><p class='ss-muted'>العافية والكتيبات التقنية وTest Prep والسرد. مصادر وفهرس وكتابة واتساق وأصالة وبحث شامل وصوت وWord وPDF وKDP.</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 استيراد وتصدير</b>CSV كامل للشريط والفهرس والنصوص والمصادر والصور.</div><div class='ss-benefit'><b>💾 حفظ اختياري</b>لا يُحفظ المشروع إلا عند الضغط على حفظ الجلسة.</div><div class='ss-benefit'><b>📄 Word وPDF وKDP</b>جهّز المخطوطة للمراجعة أو القراءة أو الطباعة أو النشر.</div></div><div class='ss-credit-note'>تُستخدم الأرصدة فقط لإجراءات الذكاء الاصطناعي. القراءة والتعديل اليدوي وCSV وWord وPDF مجانية.</div><div class='ss-trust'>لا يُنشر كتابك تلقائياً أبداً: أنت تقرر ما تعدله أو تصدره أو تنشره.</div>""",
    "中文": """<div class='ss-section'><h2>从想法到图书：一个真实示例</h2><p class='ss-muted'>侧边栏会变成目录，再变成可编辑书稿：每一步都清晰可见，并始终由你掌控。</p></div><div class='ss-proof'><div class='ss-proof-top'><b>编辑项目演示</b><span class='ss-proof-label'>示例</span></div><div class='ss-proof-grid'><div class='ss-proof-index'><b>1. 已填写侧边栏</b><span><strong>标题：</strong>瑜伽与身心健康</span><span><strong>类型：</strong>冥想 / 正念</span><span class='active'>2. 目录：章节与小节已整理</span></div><div class='ss-proof-page'><small>3. 可编辑书稿</small><h3>建立可持续的习惯</h3><p>修改、重写某一部分、聆听并在导出前检查。</p><div class='ss-proof-lines'><i></i><i></i><i></i></div></div></div></div><div class='ss-section'><h2>Scrittore Site 适合谁</h2><p class='ss-muted'>无需技术经验。</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>🌱 新作者</strong>将想法转化为可编辑的结构。</div><div class='ss-step'><strong>🛠️ 专业人士和培训师</strong>将知识和流程整理成指南和手册。</div><div class='ss-step'><strong>🎓 教师和 Test Prep 创作者</strong>创建理论、测验、模拟和答案。</div></div><div class='ss-section'><h2>如何使用</h2><p class='ss-muted'>定义项目，创建并改进内容，然后检查、保存和导出。</p></div><div class='ss-priority-grid'><div class='ss-step'><strong>1. 定义</strong>标题、语言、读者、类型和目标。</div><div class='ss-step'><strong>2. 创建</strong>目录、小节、章节或整本书。</div><div class='ss-step'><strong>3. 检查</strong>预览、语音阅读、检查和导出。</div></div><div class='ss-section'><h2>示例与工具</h2><p class='ss-muted'>健康、技术手册、Test Prep 和小说。包含来源、目录、写作、连贯性、原创性、全局搜索、语音、Word、PDF 和 KDP。</p></div><div class='ss-benefits'><div class='ss-benefit'><b>📦 导入和导出</b>包含侧边栏、目录、文本、来源和图片的完整 CSV。</div><div class='ss-benefit'><b>💾 自主保存</b>仅在选择保存会话时才保存项目。</div><div class='ss-benefit'><b>📄 Word、PDF 和 KDP</b>为编辑、阅读、打印或出版准备书稿。</div></div><div class='ss-credit-note'>积分仅用于 AI 操作。阅读、手动编辑、CSV、Word 和 PDF 均免费。</div><div class='ss-trust'>图书绝不会自动发布：由你决定修改、导出或发布什么。</div>""",
})


class CommercialCreditError(RuntimeError):
    """L'operazione IA non può iniziare perché il saldo è insufficiente."""


def mostra_crediti_esauriti() -> None:
    """Avviso chiaro in pagina: interrompe l'azione senza alterare il manoscritto."""
    st.session_state["commercial_credit_limit"] = True
    st.error("Crediti terminati")
    st.write(
        "Il tuo libro resta disponibile: puoi leggerlo, modificarlo manualmente "
        "ed esportare le parti già create. Per usare di nuovo le funzioni IA, "
        "ricarica i crediti."
    )
    if st.button("💳 Vai a Ricarica crediti", key="commercial_go_to_topup", type="primary"):
        st.session_state["commercial_open_topup"] = True
        st.rerun()


def _secret(name: str, default: str = "") -> str:
    try:
        value = st.secrets.get(name, default)
    except Exception:
        value = default
    return str(value or os.getenv(name, default)).strip()


def _mode() -> str:
    return _secret("COMMERCIAL_MODE", "live").lower()


def _supabase_ready() -> bool:
    return bool(_secret("SUPABASE_URL") and _secret("SUPABASE_ANON_KEY") and _secret("SUPABASE_SERVICE_ROLE_KEY"))


def _stripe_ready() -> bool:
    return bool(_secret("STRIPE_SECRET_KEY") and _secret("APP_BASE_URL"))


def _payments_enabled() -> bool:
    return _secret("PAYMENTS_ENABLED", "false").lower() == "true"


def _admin_emails() -> set[str]:
    """Restituisce gli indirizzi amministratore definiti nei Secrets dell'app."""
    return {
        email.strip().lower()
        for email in _secret("ADMIN_EMAILS").replace(";", ",").split(",")
        if email.strip()
    }


def _is_admin(user: dict[str, Any] | None = None) -> bool:
    """Un amministratore è riconosciuto solo da un indirizzo presente nei Secrets."""
    current_user = user or st.session_state.get("commercial_user_context") or st.session_state.get("commercial_user") or {}
    return str(current_user.get("email", "")).strip().lower() in _admin_emails()


def _supabase_headers() -> dict[str, str]:
    key = _secret("SUPABASE_SERVICE_ROLE_KEY")
    return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _supabase(method: str, path: str, *, payload: Any | None = None, params: dict | None = None) -> Any:
    url = f"{_secret('SUPABASE_URL').rstrip('/')}/{path.lstrip('/')}"
    response = requests.request(method, url, headers=_supabase_headers(), json=payload, params=params, timeout=20)
    if not response.ok:
        raise RuntimeError(f"Archivio commerciale non disponibile ({response.status_code}).")
    if not response.content:
        return None
    return response.json()


def _normalizza_codice_referral(value: Any) -> str:
    """Accetta solo il formato pubblico di un codice referral, mai testo libero."""
    code = "".join(
        carattere for carattere in str(value or "").upper()
        if carattere.isascii() and carattere.isalnum()
    )
    return code if len(code) == 12 and code.startswith("SS") else ""


def _cattura_referral_dalla_url() -> None:
    """Conserva il codice del link soltanto fino alla registrazione del nuovo utente."""
    if _mode() == "demo" or st.session_state.get("commercial_user"):
        return
    try:
        code = _normalizza_codice_referral(st.query_params.get("ref", ""))
    except Exception:
        code = ""
    if code:
        st.session_state["commercial_pending_referral_code"] = code


def _rimuovi_referral_dalla_url() -> None:
    """Evita che un vecchio link venga riassociato dopo una registrazione riuscita."""
    try:
        if "ref" in st.query_params:
            del st.query_params["ref"]
    except Exception:
        pass


def _collega_referral_nuovo_account(user_id: str) -> dict[str, Any]:
    """Registra l'invito al momento della registrazione, prima di eventuali refresh o conferme email."""
    code = _normalizza_codice_referral(
        st.session_state.get("commercial_pending_referral_code", "")
    )
    if not code:
        return {"ok": False, "status": "no_pending_referral"}
    if not user_id:
        return {"ok": False, "status": "account_id_missing"}
    if _mode() == "demo" or not _supabase_ready():
        return {"ok": False, "status": "claim_unavailable"}
    try:
        outcome = _supabase(
            "POST",
            "rest/v1/rpc/claim_writer_referral",
            payload={"p_referred_user_id": user_id, "p_code": code},
        )
    except Exception:
        # Non blocchiamo mai la registrazione dell'account: il referral è un
        # vantaggio opzionale e non deve compromettere l'accesso al software.
        return {"ok": False, "status": "claim_unavailable"}

    status = str((outcome or {}).get("status", "")) if isinstance(outcome, dict) else ""
    if status in {"claimed", "invalid_code", "self_referral", "purchase_already_exists"}:
        st.session_state.pop("commercial_pending_referral_code", None)
        _rimuovi_referral_dalla_url()
    return outcome if isinstance(outcome, dict) else {"ok": False, "status": "claim_unavailable"}


def _codice_referral_personale(user_id: str) -> str:
    """Legge il codice già creato dal database; lo rigenera solo se manca."""
    if not user_id or _mode() == "demo" or not _supabase_ready():
        return ""
    try:
        records = _supabase(
            "GET",
            "rest/v1/writer_referral_codes",
            params={"select": "code", "user_id": f"eq.{user_id}", "limit": "1"},
        ) or []
        if records:
            return _normalizza_codice_referral(records[0].get("code", ""))
        generated = _supabase(
            "POST",
            "rest/v1/rpc/ensure_writer_referral_code",
            payload={"p_user_id": user_id},
        )
        return _normalizza_codice_referral(generated)
    except Exception:
        return ""


def _riepilogo_referral(user_id: str) -> dict[str, int]:
    """Conta gli inviti dell'utente senza leggere o mostrare i dati di altri account."""
    summary = {"registered": 0, "rewarded": 0, "pending": 0}
    if not user_id or _mode() == "demo" or not _supabase_ready():
        return summary
    try:
        rows = _supabase(
            "GET",
            "rest/v1/writer_referrals",
            params={
                "select": "status",
                "referrer_user_id": f"eq.{user_id}",
                "limit": "1000",
            },
        ) or []
        summary["registered"] = len(rows)
        summary["rewarded"] = sum(1 for row in rows if row.get("status") == "rewarded")
        summary["pending"] = sum(1 for row in rows if row.get("status") == "pending")
    except Exception:
        pass
    return summary


def carica_progetto_automatico() -> dict[str, Any]:
    """Recupera l'ultima bozza dell'account senza interrompere l'editor se la tabella non è ancora configurata."""
    user = st.session_state.get("commercial_user_context") or {}
    if _mode() == "demo" or not _supabase_ready() or not user.get("id"):
        return {}
    try:
        righe = _supabase(
            "GET",
            "rest/v1/writer_project_autosaves",
            params={
                "select": "snapshot,updated_at",
                "user_id": f"eq.{user['id']}",
                # Anche se una vecchia configurazione di Supabase contenesse
                # accidentalmente piu' righe per lo stesso utente, il
                # ripristino deve leggere davvero l'ultima fotografia.
                "order": "updated_at.desc",
                "limit": "1",
            },
        )
        if not righe:
            return {}
        snapshot = righe[0].get("snapshot")
        if isinstance(snapshot, dict):
            snapshot["_autosave_updated_at"] = righe[0].get("updated_at", "")
            return snapshot
    except Exception:
        # La funzione resta compatibile con installazioni che non hanno ancora
        # eseguito la migrazione del salvataggio automatico.
        return {}
    return {}


def salva_progetto_automatico(snapshot: dict[str, Any]) -> bool:
    """Salva l'ultima bozza dell'account mediante upsert, senza crediti né chiamate IA."""
    user = st.session_state.get("commercial_user_context") or {}
    if _mode() == "demo" or not _supabase_ready() or not user.get("id"):
        return False
    try:
        url = f"{_secret('SUPABASE_URL').rstrip('/')}/rest/v1/writer_project_autosaves"
        headers = {
            **_supabase_headers(),
            "Prefer": "resolution=merge-duplicates,return=minimal",
        }
        response = requests.post(
            url,
            headers=headers,
            params={"on_conflict": "user_id"},
            json={"user_id": user["id"], "snapshot": snapshot},
            timeout=20,
        )
        return bool(response.ok)
    except Exception:
        return False


def elimina_progetto_automatico() -> bool:
    """Rimuove e verifica l'assenza della bozza cloud dell'utente corrente.

    Il reset locale può iniziare soltanto dopo una seconda lettura che conferma
    l'assenza della fotografia remota: così un ritardo o una risposta anomala
    del servizio non fa ricomparire sidebar, indice o manoscritto al riavvio.
    """
    user = st.session_state.get("commercial_user_context") or {}
    if _mode() == "demo" or not _supabase_ready() or not user.get("id"):
        return _mode() == "demo"
    try:
        filtro_utente = f"eq.{user['id']}"
        _supabase(
            "DELETE",
            "rest/v1/writer_project_autosaves",
            params={"user_id": filtro_utente},
        )
        residui = _supabase(
            "GET",
            "rest/v1/writer_project_autosaves",
            params={"select": "user_id", "user_id": filtro_utente, "limit": "1"},
        )
        return not bool(residui)
    except Exception:
        return False


def _init_demo_account() -> dict[str, Any]:
    if "commercial_demo_user" not in st.session_state:
        st.session_state["commercial_demo_user"] = {
            "id": f"demo-{uuid.uuid4().hex}",
            "email": "demo@scrittore-site.local",
            "display_name": "Utente Demo",
        }
        st.session_state["commercial_demo_credits"] = DEMO_INITIAL_CREDITS
        st.session_state["commercial_demo_ledger"] = []
    return st.session_state["commercial_demo_user"]


def _sessione_browser(action: str, refresh_token: str = "") -> str:
    """Scambia il token con il piccolo componente browser dell'app.

    Il componente, a differenza di un iframe HTML generico, restituisce il
    valore a Streamlit anche dopo un refresh. Il valore contiene soltanto il
    refresh token Supabase e viene validato nuovamente lato server.
    """
    try:
        value = _session_component(
            action=action,
            refresh_token=str(refresh_token or ""),
            key="commercial_persistent_session",
            default="",
        )
        return str(value or "").strip()
    except Exception:
        return ""


def _sincronizza_sessione_browser() -> str:
    """Esegue l'unico scambio con il componente consentito in questo rerun."""
    action = str(st.session_state.pop("commercial_session_browser_action", "read"))
    user = st.session_state.get("commercial_user") or {}
    token = user.get("refresh_token", "") if action == "save" else ""
    value = _sessione_browser(action, token)
    st.session_state["commercial_browser_session_value"] = value
    st.session_state["commercial_browser_session_action_executed"] = action
    return action


def _leggi_cookie_sessione() -> str:
    return str(st.session_state.get("commercial_browser_session_value", "") or "").strip()


def _scrivi_cookie_sessione(refresh_token: str) -> None:
    """Salva nel browser il solo token di rinnovo dell'accesso verificato."""
    if refresh_token:
        # Il salvataggio viene eseguito nel rerun successivo: in questo modo
        # il componente non è mai richiamato due volte nella stessa pagina.
        st.session_state["commercial_session_browser_action"] = "save"


def _cancella_cookie_sessione() -> None:
    """Rimuove il token persistente quando l'utente preme Esci."""
    st.session_state["commercial_session_browser_action"] = "logout"


def _ripristina_sessione_browser() -> bool:
    """Ricrea la sessione Streamlit dopo refresh, sospensione o aggiornamento.

    Non ci fidiamo mai dei dati del browser: il refresh token viene scambiato
    con Supabase e l'id utente usato dall'app proviene solo dalla risposta
    verificata di Supabase.
    """
    if _mode() == "demo" or st.session_state.get("commercial_user") or not _supabase_ready():
        return False
    refresh_token = _leggi_cookie_sessione()
    if not refresh_token:
        return False
    try:
        response = requests.post(
            f"{_secret('SUPABASE_URL').rstrip('/')}/auth/v1/token",
            headers={"apikey": _secret("SUPABASE_ANON_KEY"), "Content-Type": "application/json"},
            params={"grant_type": "refresh_token"},
            json={"refresh_token": refresh_token},
            timeout=20,
        )
        data = response.json() if response.content else {}
        user = data.get("user") or {}
        if not response.ok or not data.get("access_token") or not user.get("id"):
            raise RuntimeError("sessione non valida")
        _apri_progetto_pulito_dopo_accesso()
        st.session_state["commercial_user"] = {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token") or refresh_token,
            "id": user["id"],
            "email": user.get("email", ""),
        }
        st.session_state["commercial_session_restored"] = True
        return True
    except Exception:
        # Un token revocato o scaduto deve semplicemente richiedere un nuovo
        # accesso: non mostriamo dettagli tecnici e non blocchiamo la home.
        st.session_state["commercial_session_browser_action"] = "clear"
        return False


def _supabase_login(email: str, password: str) -> dict[str, Any]:
    url = f"{_secret('SUPABASE_URL').rstrip('/')}/auth/v1/token"
    response = requests.post(
        url,
        headers={"apikey": _secret("SUPABASE_ANON_KEY"), "Content-Type": "application/json"},
        params={"grant_type": "password"},
        json={"email": email, "password": password},
        timeout=20,
    )
    if not response.ok:
        raise RuntimeError("Accesso non riuscito. Controlla email e password.")
    data = response.json()
    return {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token", ""),
        "id": data["user"]["id"],
        "email": data["user"].get("email", email),
    }


def _apri_progetto_pulito_dopo_accesso() -> None:
    """Prepara un editor vuoto dopo un nuovo accesso.

    L'ultima stesura resta nel cloud, ma non viene mostrata né letta finché
    l'utente non preme esplicitamente “RIAPRI L'ULTIMO SALVATAGGIO”.
    """
    for chiave in list(st.session_state.keys()):
        if not chiave.startswith("commercial_"):
            del st.session_state[chiave]
    # Un reset di una sessione precedente non deve impedire il ripristino
    # manuale dell'utente dopo un nuovo accesso.
    st.session_state.pop("commercial_project_reset_requested", None)
    st.session_state.pop("commercial_project_reset_completed", None)
    st.session_state["commercial_editor_avvio_pulito"] = True


def _supabase_signup(email: str, password: str) -> dict[str, Any]:
    """Crea l'account e riconosce il suo ID in entrambi i formati restituiti da Supabase."""
    url = f"{_secret('SUPABASE_URL').rstrip('/')}/auth/v1/signup"
    payload = {"email": email.strip(), "password": password}
    app_url = _secret("APP_BASE_URL").rstrip("/")
    if app_url:
        payload["email_redirect_to"] = app_url
    response = requests.post(
        url,
        headers={"apikey": _secret("SUPABASE_ANON_KEY"), "Content-Type": "application/json"},
        json=payload,
        timeout=20,
    )
    if not response.ok:
        # Messaggi utili senza rivelare a terzi se una mail è già registrata.
        try:
            detail = json.dumps(response.json()).lower()
        except ValueError:
            detail = response.text.lower()
        if response.status_code == 429 or "rate limit" in detail:
            raise RuntimeError(
                "Invio email temporaneamente bloccato da Supabase: attendi circa "
                "un'ora prima di riprovare. Per gli utenti reali configura un SMTP personale."
            )
        if "weak_password" in detail or "weak password" in detail:
            raise RuntimeError("La password non rispetta i requisiti minimi di Supabase. Usa almeno 6 caratteri.")
        raise RuntimeError(
            "Non è stato possibile creare l'account. Se questa email è già "
            "registrata, usa Accedi oppure Password dimenticata; altrimenti "
            "riprova tra qualche minuto."
        )
    try:
        data = response.json()
    except ValueError:
        data = {}
    # A seconda della configurazione di conferma email, Supabase può restituire
    # l'utente dentro "user" oppure direttamente come oggetto principale.
    # Accettiamo entrambi i formati: il referral viene quindi associato subito
    # al nuovo account, prima che possa eseguire un acquisto.
    nested_user = data.get("user") if isinstance(data, dict) else None
    user = nested_user if isinstance(nested_user, dict) else data if isinstance(data, dict) else {}
    return {
        "id": str((user or {}).get("id", "")),
        "email": str((user or {}).get("email", email.strip())),
        # Email già registrata: Supabase restituisce un utente "finto" senza identità.
        "esistente": isinstance((user or {}).get("identities"), list) and not (user or {}).get("identities"),
    }


def _avvisa_admin_nuovo_utente(email_utente: str, invito: str = "") -> None:
    """Manda all'amministratore un'email per ogni nuova registrazione.

    Usa la stessa Gmail del pannello "Email agli utenti" e parte in un thread
    separato, così chi si registra non aspetta l'invio. Destinatari: gli
    indirizzi in ADMIN_EMAILS (o, se vuoto, la Gmail mittente). Si disattiva
    con NOTIFICA_NUOVI_UTENTI = "false" nei Secrets.
    """
    if _secret("NOTIFICA_NUOVI_UTENTI").strip().lower() in {"false", "no", "0", "off"}:
        return
    import email_admin

    conf = email_admin.configurazione_email(_secret)
    if not conf:
        return
    destinatari = sorted(_admin_emails()) or [conf["utente"]]
    try:
        from zoneinfo import ZoneInfo
        quando = dt.datetime.now(ZoneInfo("Europe/Rome")).strftime("%d/%m/%Y alle %H:%M")
    except Exception:
        quando = dt.datetime.now().strftime("%d/%m/%Y alle %H:%M")
    base_url = _secret("APP_BASE_URL")

    def _invia() -> None:
        try:
            email_admin.invia_avviso_nuovo_utente(conf, destinatari, email_utente, quando, invito, base_url)
        except Exception as errore:  # l'avviso non deve mai bloccare la registrazione
            print(f"[avviso nuovo utente] invio non riuscito: {type(errore).__name__}")

    threading.Thread(target=_invia, daemon=True).start()


def _supabase_resend_confirmation(email: str) -> None:
    """Reinvia la conferma senza rivelare se l'indirizzo è registrato."""
    url = f"{_secret('SUPABASE_URL').rstrip('/')}/auth/v1/resend"
    payload = {"type": "signup", "email": email.strip()}
    app_url = _secret("APP_BASE_URL").rstrip("/")
    if app_url:
        payload["email_redirect_to"] = app_url
    response = requests.post(
        url,
        headers={"apikey": _secret("SUPABASE_ANON_KEY"), "Content-Type": "application/json"},
        json=payload,
        timeout=20,
    )
    if not response.ok:
        raise RuntimeError("Impossibile reinviare la conferma. Attendi un minuto e riprova.")


def _supabase_recover_password(email: str) -> None:
    """Invia il link di recupero password tramite il sistema sicuro di Supabase."""
    url = f"{_secret('SUPABASE_URL').rstrip('/')}/auth/v1/recover"
    payload = {"email": email.strip()}
    redirect_url = _secret("APP_BASE_URL")
    if redirect_url:
        payload["redirect_to"] = f"{redirect_url.rstrip('/')}?auth=recovery"
    response = requests.post(
        url,
        headers={"apikey": _secret("SUPABASE_ANON_KEY"), "Content-Type": "application/json"},
        json=payload,
        timeout=20,
    )
    if not response.ok:
        raise RuntimeError("Impossibile inviare il link di recupero. Riprova tra poco.")


def _stile_pagina_accesso() -> None:
    """Grafica inchiostro e oro della pagina di accesso (solo aspetto).

    Con il segreto AREA_CLASSICA = "1" resta la grafica precedente, come
    nell'area riservata.
    """
    if _secret("AREA_CLASSICA", "").strip().lower() in ("1", "true", "si", "sì"):
        return
    base = Path(__file__).resolve().parent / "assets"
    blocchi = []
    for nome in ("area_v2.css", "accesso_v2.css"):
        file_css = base / nome
        if file_css.is_file():
            blocchi.append(file_css.read_text(encoding="utf-8"))
    if blocchi:
        st.markdown("<style>" + "\n".join(blocchi) + "</style>", unsafe_allow_html=True)


def _render_password_recovery() -> bool:
    """Mostra e completa il recupero password con controlli nativi Streamlit."""
    try:
        is_recovery = st.query_params.get("auth") == "recovery"
    except Exception:
        is_recovery = False
    if not is_recovery:
        return False
    _stile_pagina_accesso()

    # Il token_hash viene aggiunto al link dell'email di recupero. A differenza
    # dell'hash della URL, Streamlit può leggerlo in modo affidabile.
    try:
        recovery_token_hash = st.query_params.get("token_hash", "")
    except Exception:
        recovery_token_hash = ""

    supabase_url = _secret("SUPABASE_URL").rstrip("/")
    anon_key = _secret("SUPABASE_ANON_KEY")
    if not (supabase_url and anon_key):
        st.error("Reimpostazione password non disponibile. Riprova dalla pagina di accesso.")
        return True

    recovery_key = "commercial_recovery_access_token"
    access_token = st.session_state.get(recovery_key, "")
    if recovery_token_hash and not access_token:
        try:
            verification = requests.post(
                f"{supabase_url}/auth/v1/verify",
                headers={"apikey": anon_key, "Content-Type": "application/json"},
                json={"token_hash": recovery_token_hash, "type": "recovery"},
                timeout=20,
            )
            data = verification.json() if verification.content else {}
            access_token = data.get("access_token") or data.get("session", {}).get("access_token", "")
            if not verification.ok or not access_token:
                raise RuntimeError("invalid recovery token")
            st.session_state[recovery_key] = access_token

            # Il token serve una sola volta: lo conserviamo solo nella sessione
            # e lo togliamo dall'indirizzo prima di mostrare il form.
            st.query_params.clear()
            st.query_params["auth"] = "recovery"
            st.rerun()
        except Exception:
            st.error("Link non valido o scaduto. Richiedi un nuovo link e riprova.")
            if st.button("Torna all'accesso", key="commercial_invalid_recovery_back"):
                st.query_params.clear()
                st.session_state["commercial_show_auth"] = True
                st.rerun()
            return True

    if not access_token:
        st.error("Link non valido o scaduto. Richiedi un nuovo link e riprova.")
        if st.button("Torna all'accesso", key="commercial_missing_recovery_back"):
            st.query_params.clear()
            st.session_state["commercial_show_auth"] = True
            st.rerun()
        return True

    st.title("Imposta una nuova password")
    st.caption("Scegli una nuova password per il tuo account.")
    password = st.text_input("Nuova password", type="password", key="commercial_recovery_password")
    repeat_password = st.text_input("Ripeti la nuova password", type="password", key="commercial_recovery_password_repeat")
    if st.button("Salva nuova password", type="primary", key="commercial_save_recovery_password"):
        if password != repeat_password:
            st.error("Le due password non coincidono.")
        else:
            response = requests.put(
                f"{supabase_url}/auth/v1/user",
                headers={
                    "apikey": anon_key,
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json={"password": password},
                timeout=20,
            )
            if response.ok:
                st.session_state.pop(recovery_key, None)
                st.session_state["commercial_password_updated_notice"] = True
                st.session_state["commercial_show_auth"] = True
                st.query_params.clear()
                st.rerun()
            elif response.status_code == 422:
                st.error("La password non è accettata dal servizio di autenticazione. Prova una password diversa.")
            else:
                st.error("Non è stato possibile aggiornare la password. Richiedi un nuovo link e riprova.")
    return True


HOME_AI_ENGINES_COPY = {
    "Italiano": ("Due cervelli AI, una scelta chiara", "Scegli il motore prima di iniziare il progetto. I pacchetti restano uguali; cambia il consumo delle elaborazioni.", "Cervello costoso", "Il cervello completo: scrittura, ricerca web, fonti, verifica copyright web e controlli.", "Scrittura: 1 credito per operazione · Indice completo: 10 crediti · Coerenza completa: 10 crediti.", "Cervello economico", "Cervello autonomo per ricerca web con fonti visibili, indice, fonti caricate, scrittura e controlli editoriali.", "Rapporto 1:3 con il cervello costoso · Scrittura: 1 credito ogni 3 operazioni · Indice completo: 10 unità interne (3⅓ crediti).", "La verifica copyright sul web resta disponibile con il cervello costoso; puoi caricare immagini esterne nel progetto."),
    "English": ("Two AI brains, one clear choice", "Choose the engine before starting. Credit packages stay the same; AI consumption changes.", "Expensive brain", "The complete brain: writing, web research, sources, web copyright checks and review tools.", "Writing: 1 credit per operation · Full outline: 10 credits · Full coherence check: 10 credits.", "Economy brain", "An independent brain for web research with visible sources, outlines, uploaded sources, writing and editorial checks.", "1:3 ratio with the expensive brain · Writing: 1 credit every 3 operations · Full outline: 10 internal units (3⅓ credits).", "Web copyright checks remain available with the expensive brain; you can upload external images to the project."),
    "Español": ("Dos cerebros de IA, una elección clara", "Elige el motor antes de empezar. Los paquetes no cambian; cambia el consumo de IA.", "Cerebro caro", "El cerebro completo: redacción, búsqueda web, fuentes, control de copyright web y revisión.", "Redacción: 1 crédito por operación · Índice completo: 10 créditos · Coherencia completa: 10 créditos.", "Cerebro económico", "Cerebro independiente para búsqueda web con fuentes visibles, índices, fuentes cargadas, redacción y controles editoriales.", "Relación 1:3 con el cerebro caro · Redacción: 1 crédito cada 3 operaciones · Índice completo: 10 unidades internas (3⅓ créditos).", "El control de copyright web sigue disponible con el cerebro caro; puedes cargar imágenes externas en el proyecto."),
    "Français": ("Deux cerveaux IA, un choix clair", "Choisissez le moteur avant de commencer. Les forfaits restent identiques ; la consommation IA change.", "Cerveau coûteux", "Le cerveau complet : rédaction, recherche web, sources, contrôle de copyright web et révision.", "Rédaction : 1 crédit par opération · Plan complet : 10 crédits · Cohérence complète : 10 crédits.", "Cerveau économique", "Cerveau indépendant pour recherche web avec sources visibles, plans, sources importées, rédaction et contrôles éditoriaux.", "Rapport 1:3 avec le cerveau coûteux · Rédaction : 1 crédit toutes les 3 opérations · Plan complet : 10 unités internes (3⅓ crédits).", "Le contrôle de copyright web reste disponible avec le cerveau coûteux ; vous pouvez importer des images externes dans le projet."),
    "Deutsch": ("Zwei KI-Gehirne, eine klare Wahl", "Wählen Sie die Engine vor Projektbeginn. Die Pakete bleiben gleich, der KI-Verbrauch ändert sich.", "„Teures Gehirn“", "Das vollständige Gehirn: Schreiben, Webrecherche, Quellen, Web-Urheberrechtsprüfung und redaktionelle Prüfung.", "Schreiben: 1 Credit je Vorgang · Vollständige Gliederung: 10 Credits · Kohärenzprüfung: 10 Credits.", "„Sparsames Gehirn“", "Eigenständiges Gehirn für Webrecherche mit sichtbaren Quellen, Gliederung, hochgeladene Quellen, Schreiben und redaktionelle Prüfungen.", "Verhältnis 1:3 zu „Teures Gehirn“ · Schreiben: 1 Credit je 3 Vorgänge · Vollständige Gliederung: 10 interne Einheiten (3⅓ Credits).", "Die Web-Urheberrechtsprüfung bleibt mit „Teures Gehirn“ verfügbar; externe Bilder können ins Projekt hochgeladen werden."),
    "Română": ("Două creiere AI, o alegere clară", "Alege motorul înainte de proiect. Pachetele rămân la fel; consumul AI se schimbă.", "„Creier scump”", "Creierul complet: scriere, cercetare web, surse, control copyright web și verificări.", "Scriere: 1 credit per operațiune · Cuprins complet: 10 credite · Coerență completă: 10 credite.", "„Creier economic”", "Creier independent pentru cercetare web cu surse vizibile, cuprins, surse încărcate, scriere și controale editoriale.", "Raport 1:3 cu „Creier scump” · Scriere: 1 credit la 3 operațiuni · Cuprins complet: 10 unități interne (3⅓ credite).", "Controlul copyright web rămâne disponibil cu „Creier scump”; poți încărca imagini externe în proiect."),
    "Русский": ("Два ИИ-движка — понятный выбор", "Выберите движок до начала проекта. Пакеты не меняются, меняется расход ИИ.", "«Дорогой мозг»", "Полный движок: текст, веб-поиск, источники, веб-проверка авторских прав и редактура.", "Текст: 1 кредит за операцию · Полное оглавление: 10 кредитов · Полная проверка: 10 кредитов.", "«Экономный мозг»", "Отдельный движок для веб-поиска с видимыми источниками, оглавления, загруженных источников, текста и редакторских проверок.", "Соотношение 1:3 с «Дорогой мозг» · Текст: 1 кредит за 3 операции · Полное оглавление: 10 внутренних единиц (3⅓ кредита).", "Веб-проверка авторских прав остаётся доступной с «Дорогой мозг»; внешние изображения можно загрузить в проект."),
    "العربية": ("عقلان للذكاء الاصطناعي، اختيار واضح", "اختر المحرك قبل بدء المشروع. تبقى الباقات نفسها ويتغير استهلاك الذكاء الاصطناعي.", "العقل المكلف", "العقل الكامل: كتابة وبحث ويب ومصادر وفحص حقوق الويب ومراجعة.", "الكتابة: رصيد واحد لكل عملية · الفهرس الكامل: 10 أرصدة · فحص الاتساق: 10 أرصدة.", "العقل الاقتصادي", "عقل مستقل للبحث على الويب مع مصادر ظاهرة، والفهرس والمصادر المرفوعة والكتابة والفحوص التحريرية.", "نسبة 1:3 مع العقل المكلف · الكتابة: رصيد واحد لكل 3 عمليات · الفهرس الكامل: 10 وحدات داخلية (3⅓ رصيد).", "فحص حقوق الويب متاح مع العقل المكلف؛ ويمكنك رفع صور خارجية إلى المشروع."),
    "中文": ("两种 AI 引擎，清晰选择", "在开始项目前选择引擎。积分包不变，AI 消耗不同。", "高价大脑", "完整引擎：写作、网页研究、资料来源、网页版权检查和编辑检查。", "写作：每次操作 1 积分 · 完整目录：10 积分 · 完整一致性检查：10 积分。", "经济大脑", "独立引擎，提供可见来源的网页研究、目录、上传资料、写作和编辑检查。", "与高价大脑的比例为 1:3 · 写作：每 3 次操作 1 积分 · 完整目录：10 个内部单位（3⅓ 积分）。", "网页版权检查仍由高价大脑提供；你可以向项目上传外部图片。"),
}

# Funzione editoriale opzionale, presentata nella home senza promettere che
# l'AI inventi esperienze dell'autore o renda obbligatorio un passaggio in più.
HOME_PERSONALIZATION_COPY = {
    "Italiano": ("Un libro che conserva la tua impronta", "Personalizza il tuo libro", "Aggiungi, solo se vuoi, voce autoriale, esempi, priorità e confini. Scrittore Site li conserva nel progetto e li usa per ricerca, indice e stesura senza trasformarli in testo copiato.", "Pause guidate opzionali", "Prima delle Parti o della conclusione puoi fermare la stesura, aggiungere un dettaglio e riprendere. Nessun credito viene usato per queste risposte."),
    "English": ("A book that keeps your voice", "Personalize your book", "Optionally add author voice, examples, priorities and boundaries. Scrittore Site saves them with the project and uses them for research, outline and writing without copying them into the manuscript.", "Optional guided pauses", "Before Parts or the conclusion, you can pause writing, add a detail and resume. These answers use no credits."),
    "Español": ("Un libro que conserva tu voz", "Personaliza tu libro", "Añade, solo si quieres, voz de autor, ejemplos, prioridades y límites. Scrittore Site los guarda en el proyecto y los usa para investigación, índice y redacción sin copiarlos en el manuscrito.", "Pausas guiadas opcionales", "Antes de las Partes o de la conclusión puedes pausar, añadir un detalle y continuar. Estas respuestas no consumen créditos."),
    "Français": ("Un livre qui conserve votre voix", "Personnalisez votre livre", "Ajoutez, si vous le souhaitez, voix d'auteur, exemples, priorités et limites. Scrittore Site les conserve dans le projet et les utilise pour la recherche, le plan et la rédaction sans les copier dans le manuscrit.", "Pauses guidées facultatives", "Avant les parties ou la conclusion, vous pouvez interrompre, ajouter un détail et reprendre. Ces réponses ne consomment aucun crédit."),
    "Deutsch": ("Ein Buch mit Ihrer eigenen Stimme", "Personalisiere dein Buch", "Füge bei Bedarf Autorenstimme, Beispiele, Prioritäten und Grenzen hinzu. Scrittore Site speichert sie im Projekt und nutzt sie für Recherche, Inhaltsverzeichnis und Text ohne sie in das Manuskript zu kopieren.", "Optionale geführte Pausen", "Vor Teilen oder dem Schluss kannst du die Erstellung anhalten, einen Hinweis ergänzen und fortsetzen. Dafür werden keine Credits verwendet."),
    "Română": ("O carte care îți păstrează vocea", "Personalizează cartea", "Adaugă, doar dacă vrei, vocea autorului, exemple, priorități și limite. Scrittore Site le salvează în proiect și le folosește pentru cercetare, cuprins și redactare fără să le copieze în manuscris.", "Pauze ghidate opționale", "Înainte de părți sau concluzie poți opri redactarea, adăuga un detaliu și relua. Aceste răspunsuri nu consumă credite."),
    "Русский": ("Книга, сохраняющая ваш голос", "Персонализируйте книгу", "При желании добавьте авторский голос, примеры, приоритеты и границы. Scrittore Site сохраняет их в проекте и использует для исследования, оглавления и текста без копирования в рукопись.", "Необязательные управляемые паузы", "Перед частями или заключением можно приостановить работу, добавить деталь и продолжить. Ответы не расходуют кредиты."),
    "العربية": ("كتاب يحتفظ بصوتك", "خصص كتابك", "أضف، إذا رغبت، صوت المؤلف والأمثلة والأولويات والحدود. يحفظها Scrittore Site داخل المشروع ويستخدمها للبحث والفهرس والكتابة من دون نسخها في المخطوط.", "توقفات موجّهة اختيارية", "قبل الأجزاء أو الخاتمة يمكنك إيقاف الكتابة وإضافة تفصيل ثم المتابعة. هذه الإجابات لا تستهلك أرصدة."),
    "中文": ("保留你个人声音的图书", "个性化你的图书", "可按需添加作者声音、案例、重点和边界。Scrittore Site 会将其保存在项目中，用于研究、目录和写作，但不会照搬到手稿中。", "可选引导暂停", "在各部分或结论前可暂停写作、补充细节并继续。这些回答不消耗积分。"),
}

# Struttura sintetica della home: le funzioni restano tutte disponibili,
# ma la prima lettura accompagna l'utente con pochi passaggi chiari.
HOME_COMPACT_COPY = {
    "Italiano": {"core": ("Tutto il necessario, senza complicazioni", "Quattro passaggi chiari dall'idea al manoscritto."), "cards": (("1", "Imposta il progetto", "Lingua, titolo, genere, pubblico e obiettivo."), ("2", "Crea l'indice", "Fonti, struttura professionale e correzioni mirate."), ("3", "Scrivi e migliora", "Una sezione, un capitolo o tutto il libro: decidi tu."), ("4", "Controlla ed esporta", "Anteprima, verifiche, Word, PDF, KDP e CSV.")), "steps": (("1", "Definisci", "Compila il brief guidato."), ("2", "Scrivi", "Genera, leggi e modifica."), ("3", "Conserva", "Salva ed esporta quando vuoi.")), "details": "Tutte le funzioni e i dettagli", "optional": "Personalizzazione e pause guidate (opzionali)"},
    "English": {"core": ("Everything you need, without complexity", "Four clear steps from idea to manuscript."), "cards": (("1", "Set up your project", "Language, title, genre, audience and goal."), ("2", "Build the outline", "Sources, professional structure and targeted improvements."), ("3", "Write and improve", "One section, a chapter or the whole book: you decide."), ("4", "Review and export", "Preview, checks, Word, PDF, KDP and CSV.")), "steps": (("1", "Define", "Complete the guided brief."), ("2", "Write", "Generate, read and edit."), ("3", "Keep", "Save and export when you choose.")), "details": "All features and details", "optional": "Personalization and guided pauses (optional)"},
    "Español": {"core": ("Todo lo necesario, sin complicaciones", "Cuatro pasos claros de la idea al manuscrito."), "cards": (("1", "Configura el proyecto", "Idioma, título, género, público y objetivo."), ("2", "Crea el índice", "Fuentes, estructura profesional y mejoras específicas."), ("3", "Escribe y mejora", "Una sección, un capítulo o todo el libro: tú decides."), ("4", "Revisa y exporta", "Vista previa, controles, Word, PDF, KDP y CSV.")), "steps": (("1", "Define", "Completa el briefing guiado."), ("2", "Escribe", "Genera, lee y edita."), ("3", "Conserva", "Guarda y exporta cuando quieras.")), "details": "Todas las funciones y detalles", "optional": "Personalización y pausas guiadas (opcionales)"},
    "Français": {"core": ("Tout l'essentiel, sans complexité", "Quatre étapes claires de l'idée au manuscrit."), "cards": (("1", "Configurez le projet", "Langue, titre, genre, public et objectif."), ("2", "Créez le plan", "Sources, structure professionnelle et améliorations ciblées."), ("3", "Écrivez et améliorez", "Une section, un chapitre ou tout le livre : vous décidez."), ("4", "Vérifiez et exportez", "Aperçu, contrôles, Word, PDF, KDP et CSV.")), "steps": (("1", "Définissez", "Remplissez le brief guidé."), ("2", "Écrivez", "Générez, lisez et modifiez."), ("3", "Conservez", "Sauvegardez et exportez quand vous voulez.")), "details": "Toutes les fonctions et les détails", "optional": "Personnalisation et pauses guidées (facultatives)"},
    "Deutsch": {"core": ("Alles Wesentliche, ohne Komplexität", "Vier klare Schritte von der Idee zum Manuskript."), "cards": (("1", "Projekt einrichten", "Sprache, Titel, Genre, Zielgruppe und Ziel."), ("2", "Gliederung erstellen", "Quellen, professionelle Struktur und gezielte Verbesserungen."), ("3", "Schreiben und verbessern", "Abschnitt, Kapitel oder ganzes Buch: Sie entscheiden."), ("4", "Prüfen und exportieren", "Vorschau, Prüfungen, Word, PDF, KDP und CSV.")), "steps": (("1", "Definieren", "Geführtes Briefing ausfüllen."), ("2", "Schreiben", "Erstellen, lesen und bearbeiten."), ("3", "Bewahren", "Speichern und exportieren, wenn Sie möchten.")), "details": "Alle Funktionen und Details", "optional": "Personalisierung und geführte Pausen (optional)"},
    "Română": {"core": ("Tot ce ai nevoie, fără complicații", "Patru pași clari de la idee la manuscris."), "cards": (("1", "Configurează proiectul", "Limbă, titlu, gen, public și obiectiv."), ("2", "Creează cuprinsul", "Surse, structură profesională și îmbunătățiri precise."), ("3", "Scrie și îmbunătățește", "O secțiune, un capitol sau cartea întreagă: tu decizi."), ("4", "Verifică și exportă", "Previzualizare, controale, Word, PDF, KDP și CSV.")), "steps": (("1", "Definește", "Completează brief-ul ghidat."), ("2", "Scrie", "Generează, citește și editează."), ("3", "Păstrează", "Salvează și exportă când vrei.")), "details": "Toate funcțiile și detaliile", "optional": "Personalizare și pauze ghidate (opționale)"},
    "Русский": {"core": ("Всё необходимое — без сложности", "Четыре понятных шага от идеи до рукописи."), "cards": (("1", "Настройте проект", "Язык, название, жанр, аудитория и цель."), ("2", "Создайте план", "Источники, профессиональная структура и точечные улучшения."), ("3", "Пишите и улучшайте", "Раздел, глава или вся книга — решаете вы."), ("4", "Проверьте и экспортируйте", "Предпросмотр, проверки, Word, PDF, KDP и CSV.")), "steps": (("1", "Определите", "Заполните понятный бриф."), ("2", "Пишите", "Создавайте, читайте и редактируйте."), ("3", "Сохраните", "Сохраняйте и экспортируйте, когда хотите.")), "details": "Все функции и подробности", "optional": "Персонализация и управляемые паузы (необязательно)"},
    "العربية": {"core": ("كل ما تحتاجه، بلا تعقيد", "أربع خطوات واضحة من الفكرة إلى المخطوطة."), "cards": (("1", "أعِدّ المشروع", "اللغة والعنوان والنوع والجمهور والهدف."), ("2", "أنشئ الفهرس", "مصادر وبنية احترافية وتحسينات محددة."), ("3", "اكتب وحسّن", "قسم أو فصل أو الكتاب كاملاً: القرار لك."), ("4", "راجع وصدّر", "معاينة وفحوص وWord وPDF وKDP وCSV.")), "steps": (("1", "حدّد", "أكمل الموجز الإرشادي."), ("2", "اكتب", "أنشئ واقرأ وعدّل."), ("3", "احفظ", "احفظ وصدّر متى شئت.")), "details": "كل الوظائف والتفاصيل", "optional": "تخصيص وتوقفات موجهة (اختيارية)"},
    "中文": {"core": ("所需功能，一目了然", "从想法到书稿，只需四个清晰步骤。"), "cards": (("1", "设置项目", "语言、标题、类型、读者和目标。"), ("2", "创建目录", "资料来源、专业结构和针对性优化。"), ("3", "写作并改进", "一个小节、一章或整本书，由你决定。"), ("4", "检查并导出", "预览、检查、Word、PDF、KDP 和 CSV。")), "steps": (("1", "定义", "填写引导式简报。"), ("2", "写作", "生成、阅读和编辑。"), ("3", "保存", "按需保存并导出。")), "details": "全部功能与详细说明", "optional": "个性化与引导暂停（可选）"},
}

# Una sola descrizione compatta nella home: informa senza aggiungere pulsanti
# o deviazioni nel percorso di accesso al software.
HOME_NICHE_FEATURE = {
    "Italiano": ("🔎 Trova la tua nicchia", "Ragiona con la Chat della nicchia: valuta domanda, concorrenza e opportunità, poi ottieni un prompt pronto da copiare nella Chat guidata."),
    "English": ("🔎 Find your niche", "Use the Niche chat to assess demand, competition and opportunity, then receive a prompt ready to copy into the Guided chat."),
    "Español": ("🔎 Encuentra tu nicho", "Habla con el Chat de nicho: evalúa demanda, competencia y oportunidad, y recibe un prompt para copiar en el Chat guiado."),
    "Français": ("🔎 Trouvez votre niche", "Échangez avec le Chat de niche : évaluez demande, concurrence et opportunité, puis obtenez un prompt à copier dans le Chat guidé."),
    "Deutsch": ("🔎 Finde deine Nische", "Nutze den Nischen-Chat: Bewerte Nachfrage, Wettbewerb und Chance und erhalte danach einen Prompt für den geführten Chat."),
    "Română": ("🔎 Găsește-ți nișa", "Discută cu Chatul nișei: evaluează cererea, concurența și oportunitatea, apoi primești un prompt de copiat în Chatul ghidat."),
    "Русский": ("🔎 Найдите свою нишу", "Обсудите идею в чате ниши: оцените спрос, конкуренцию и возможность, затем получите промпт для управляемого чата."),
    "العربية": ("🔎 اعثر على مجالك", "تحدث مع دردشة المجال لتقييم الطلب والمنافسة والفرصة، ثم احصل على مطالبة جاهزة لنسخها إلى الدردشة الموجّهة."),
    "中文": ("🔎 找到你的细分市场", "使用细分市场聊天评估需求、竞争和机会，然后获得可复制到引导式聊天的提示词。"),
}

# Promessa centrale della home: il software non è una chat isolata, ma un
# percorso editoriale che porta dall'idea a un manoscritto pronto da pubblicare.
HOME_IDEA_TO_BOOK_COPY = {
    "Italiano": {"headline": "HO UN’IDEA →<br>VOGLIO UN LIBRO PUBBLICATO", "subtitle": "Dalla nicchia al manoscritto: un percorso guidato per progettare, scrivere, controllare ed esportare il tuo libro.", "core": ("Dall’idea al libro pubblicabile", "Quattro passaggi chiari, con te sempre al comando."), "cards": (("1", "Hai un’idea", "Valuta la nicchia in modo facoltativo e trova un angolo editoriale concreto."), ("2", "Dai forma al progetto", "Chat guidata, sidebar, lettore e obiettivo definiscono la direzione."), ("3", "Scrivi il tuo libro", "Indice, capitoli e revisioni restano visibili e modificabili."), ("4", "Preparalo alla pubblicazione", "Controlli, Word, PDF, CSV e formattazione KDP quando sei pronto."))},
    "English": {"headline": "I HAVE AN IDEA →<br>I WANT A PUBLISHED BOOK", "subtitle": "From niche to manuscript: a guided path to plan, write, review and export your book.", "core": ("From idea to a publishable book", "Four clear steps, while you remain in control."), "cards": (("1", "You have an idea", "Optionally assess the niche and find a concrete editorial angle."), ("2", "Shape the project", "Guided chat, sidebar, reader and goal define the direction."), ("3", "Write your book", "Outline, chapters and revisions remain visible and editable."), ("4", "Prepare it for publishing", "Checks, Word, PDF, CSV and KDP formatting when you are ready."))},
    "Español": {"headline": "TENGO UNA IDEA →<br>QUIERO UN LIBRO PUBLICADO", "subtitle": "Del nicho al manuscrito: un recorrido guiado para planificar, escribir, revisar y exportar tu libro.", "core": ("De la idea a un libro publicable", "Cuatro pasos claros, con el control siempre en tus manos."), "cards": (("1", "Tienes una idea", "Evalúa opcionalmente el nicho y encuentra un enfoque editorial concreto."), ("2", "Da forma al proyecto", "Chat guiado, barra lateral, lector y objetivo definen la dirección."), ("3", "Escribe tu libro", "Índice, capítulos y revisiones permanecen visibles y editables."), ("4", "Prepáralo para publicar", "Controles, Word, PDF, CSV y formato KDP cuando estés listo."))},
    "Français": {"headline": "J’AI UNE IDÉE →<br>JE VEUX UN LIVRE PUBLIÉ", "subtitle": "De la niche au manuscrit : un parcours guidé pour concevoir, écrire, vérifier et exporter votre livre.", "core": ("De l’idée à un livre publiable", "Quatre étapes claires, tout en gardant le contrôle."), "cards": (("1", "Vous avez une idée", "Évaluez la niche si vous le souhaitez et trouvez un angle éditorial concret."), ("2", "Donnez forme au projet", "Chat guidé, barre latérale, lecteur et objectif définissent la direction."), ("3", "Écrivez votre livre", "Plan, chapitres et révisions restent visibles et modifiables."), ("4", "Préparez-le à la publication", "Contrôles, Word, PDF, CSV et mise en forme KDP quand vous êtes prêt."))},
    "Deutsch": {"headline": "ICH HABE EINE IDEE →<br>ICH MÖCHTE EIN BUCH VERÖFFENTLICHEN", "subtitle": "Von der Nische zum Manuskript: ein geführter Weg, um dein Buch zu planen, zu schreiben, zu prüfen und zu exportieren.", "core": ("Von der Idee zum veröffentlichungsreifen Buch", "Vier klare Schritte, bei denen du die Kontrolle behältst."), "cards": (("1", "Du hast eine Idee", "Bewerte optional die Nische und finde einen konkreten redaktionellen Blickwinkel."), ("2", "Gestalte dein Projekt", "Geführter Chat, Seitenleiste, Leser und Ziel geben die Richtung vor."), ("3", "Schreibe dein Buch", "Gliederung, Kapitel und Überarbeitungen bleiben sichtbar und editierbar."), ("4", "Bereite die Veröffentlichung vor", "Prüfungen, Word, PDF, CSV und KDP-Formatierung, wenn du bereit bist."))},
    "Română": {"headline": "AM O IDEE →<br>VREAU O CARTE PUBLICATĂ", "subtitle": "De la nișă la manuscris: un parcurs ghidat pentru a proiecta, scrie, verifica și exporta cartea.", "core": ("De la idee la o carte publicabilă", "Patru pași clari, iar tu păstrezi mereu controlul."), "cards": (("1", "Ai o idee", "Evaluează opțional nișa și găsește un unghi editorial concret."), ("2", "Dă formă proiectului", "Chatul ghidat, bara laterală, cititorul și obiectivul stabilesc direcția."), ("3", "Scrie-ți cartea", "Cuprinsul, capitolele și reviziile rămân vizibile și editabile."), ("4", "Pregătește publicarea", "Controale, Word, PDF, CSV și formatare KDP când ești pregătit."))},
    "Русский": {"headline": "У МЕНЯ ЕСТЬ ИДЕЯ →<br>Я ХОЧУ ОПУБЛИКОВАННУЮ КНИГУ", "subtitle": "От ниши до рукописи: управляемый путь, чтобы спланировать, написать, проверить и экспортировать книгу.", "core": ("От идеи к книге, готовой к публикации", "Четыре понятных шага, при этом контроль остаётся у вас."), "cards": (("1", "У вас есть идея", "При желании оцените нишу и найдите конкретный редакционный угол."), ("2", "Сформируйте проект", "Управляемый чат, панель, читатель и цель задают направление."), ("3", "Напишите книгу", "План, главы и правки остаются видимыми и редактируемыми."), ("4", "Подготовьте к публикации", "Проверки, Word, PDF, CSV и форматирование KDP, когда вы готовы."))},
    "العربية": {"headline": "لدي فكرة →<br>أريد كتاباً منشوراً", "subtitle": "من المجال إلى المخطوطة: مسار موجّه لتخطيط كتابك وكتابته ومراجعته وتصديره.", "core": ("من الفكرة إلى كتاب جاهز للنشر", "أربع خطوات واضحة مع بقاء التحكم بيدك."), "cards": (("1", "لديك فكرة", "قيّم المجال اختيارياً وابحث عن زاوية تحريرية عملية."), ("2", "شكّل المشروع", "الدردشة الموجّهة والشريط الجانبي والقارئ والهدف تحدد الاتجاه."), ("3", "اكتب كتابك", "يبقى الفهرس والفصول والمراجعات مرئية وقابلة للتعديل."), ("4", "جهّزه للنشر", "الفحوصات وWord وPDF وCSV وتنسيق KDP عندما تكون جاهزاً."))},
    "中文": {"headline": "我有一个想法 →<br>我想出版一本书", "subtitle": "从细分市场到书稿：引导你完成图书的规划、写作、检查和导出。", "core": ("从想法到可出版的图书", "四个清晰步骤，始终由你掌控。"), "cards": (("1", "你有一个想法", "可选地评估细分市场，找到具体的出版角度。"), ("2", "塑造项目", "引导式聊天、侧边栏、阅读器和目标共同确定方向。"), ("3", "写下你的书", "目录、章节和修改始终可见且可编辑。"), ("4", "为出版做好准备", "准备好后使用检查、Word、PDF、CSV 与 KDP 排版。"))},
}

# Titoli brevi per la nuova composizione editoriale della pagina pubblica.
HOME_EDITORIAL_HEADLINES = {
    "Italiano": "Hai un’idea.<br>Scrivi il tuo libro.",
    "English": "Have an idea.<br>Write your book.",
    "Español": "Tienes una idea.<br>Escribe tu libro.",
    "Français": "Une idée.<br>Écrivez votre livre.",
    "Deutsch": "Deine Idee.<br>Dein Buch.",
    "Română": "Ai o idee.<br>Scrie-ți cartea.",
    "Русский": "Есть идея.<br>Напишите книгу.",
    "العربية": "لديك فكرة.<br>اكتب كتابك.",
    "中文": "有想法。<br>写成一本书。",
}

# Vantaggi esplicitati con misura: non sostituisce le capacità di una chat,
# ma chiarisce il valore del flusso editoriale integrato di Scrittore Site.
HOME_ADVANTAGES_COPY = {
    "Italiano": ("I vantaggi di Scrittore Site", "Una classica chat AI può aiutare a scrivere. Scrittore Site trasforma quell'aiuto in un progetto editoriale ordinato e controllabile.", (("🧭", "Un percorso, non una pagina vuota", "Brief, fonti, indice, stesura e revisione restano collegati nello stesso progetto."), ("💾", "Memoria e recupero del lavoro", "Sidebar, indice e testi possono essere salvati, riaperti ed esportati in un CSV completo."), ("🔎", "Controlli editoriali nel punto giusto", "Coerenza, completezza, ripetizioni e qualità vengono verificati prima dell'esportazione."), ("📚", "Un risultato pronto da lavorare", "Anteprima, lettore vocale, Word, PDF e formattazione KDP aiutano a passare dalla bozza al manoscritto."))),
    "English": ("Why choose Scrittore Site", "A standard AI chat can help you write. Scrittore Site turns that help into an organized, controllable editorial project.", (("🧭", "A workflow, not a blank page", "Brief, sources, outline, writing and review remain connected in one project."), ("💾", "Memory and project recovery", "Sidebar, outline and text can be saved, reopened and exported in a complete CSV."), ("🔎", "Editorial checks at the right time", "Consistency, completeness, repetition and quality are checked before export."), ("📚", "A manuscript ready to work on", "Preview, voice reader, Word, PDF and KDP formatting help move from draft to manuscript."))),
    "Español": ("Las ventajas de Scrittore Site", "Una chat de IA clásica puede ayudarte a escribir. Scrittore Site convierte esa ayuda en un proyecto editorial ordenado y controlable.", (("🧭", "Un recorrido, no una página vacía", "Briefing, fuentes, índice, redacción y revisión permanecen conectados en un mismo proyecto."), ("💾", "Memoria y recuperación", "Barra lateral, índice y textos se pueden guardar, reabrir y exportar en un CSV completo."), ("🔎", "Controles editoriales en el momento adecuado", "Coherencia, integridad, repeticiones y calidad se comprueban antes de exportar."), ("📚", "Un manuscrito listo para trabajar", "Vista previa, lector de voz, Word, PDF y formato KDP ayudan a pasar del borrador al manuscrito."))),
    "Français": ("Les avantages de Scrittore Site", "Une conversation IA classique peut aider à écrire. Scrittore Site transforme cette aide en projet éditorial ordonné et contrôlable.", (("🧭", "Un parcours, pas une page vide", "Brief, sources, plan, rédaction et révision restent liés dans un même projet."), ("💾", "Mémoire et reprise du projet", "Barre latérale, plan et textes peuvent être enregistrés, rouverts et exportés dans un CSV complet."), ("🔎", "Des contrôles éditoriaux au bon moment", "Cohérence, complétude, répétitions et qualité sont vérifiées avant l'export."), ("📚", "Un manuscrit prêt à être travaillé", "Aperçu, lecteur vocal, Word, PDF et mise en forme KDP aident à passer du brouillon au manuscrit."))),
    "Deutsch": ("Die Vorteile von Scrittore Site", "Ein gewöhnlicher KI-Chat kann beim Schreiben helfen. Scrittore Site macht daraus ein geordnetes, kontrollierbares Redaktionsprojekt.", (("🧭", "Ein Ablauf statt einer leeren Seite", "Briefing, Quellen, Gliederung, Schreiben und Überarbeitung bleiben in einem Projekt verbunden."), ("💾", "Speichern und Wiederaufnehmen", "Seitenleiste, Gliederung und Texte können gespeichert, erneut geöffnet und als vollständige CSV exportiert werden."), ("🔎", "Redaktionelle Kontrolle zum richtigen Zeitpunkt", "Kohärenz, Vollständigkeit, Wiederholungen und Qualität werden vor dem Export geprüft."), ("📚", "Ein Manuskript zur Weiterarbeit", "Vorschau, Sprachleser, Word, PDF und KDP-Formatierung führen vom Entwurf zum Manuskript."))),
    "Română": ("Avantajele Scrittore Site", "O conversație AI obișnuită te poate ajuta să scrii. Scrittore Site transformă acel ajutor într-un proiect editorial ordonat și controlabil.", (("🧭", "Un parcurs, nu o pagină goală", "Brief-ul, sursele, cuprinsul, scrierea și revizia rămân legate în același proiect."), ("💾", "Memorie și reluarea proiectului", "Bara laterală, cuprinsul și textele pot fi salvate, redeschise și exportate într-un CSV complet."), ("🔎", "Controale editoriale la momentul potrivit", "Coerența, completitudinea, repetițiile și calitatea sunt verificate înainte de export."), ("📚", "Un manuscris gata de lucru", "Previzualizarea, cititorul vocal, Word, PDF și formatarea KDP ajută trecerea de la schiță la manuscris."))),
    "Русский": ("Преимущества Scrittore Site", "Обычный чат с ИИ может помочь писать. Scrittore Site превращает эту помощь в упорядоченный и контролируемый редакционный проект.", (("🧭", "Маршрут вместо пустой страницы", "Бриф, источники, план, текст и редактура остаются связанными в одном проекте."), ("💾", "Память и восстановление проекта", "Панель, план и тексты можно сохранить, открыть снова и экспортировать в полном CSV."), ("🔎", "Редакторские проверки вовремя", "Связность, полнота, повторы и качество проверяются перед экспортом."), ("📚", "Рукопись, готовая к работе", "Предпросмотр, голосовое чтение, Word, PDF и форматирование KDP помогают перейти от черновика к рукописи."))),
    "العربية": ("مزايا Scrittore Site", "يمكن لمحادثة ذكاء اصطناعي عادية أن تساعدك في الكتابة. يحوّل Scrittore Site هذه المساعدة إلى مشروع تحريري منظم وقابل للتحكم.", (("🧭", "مسار لا صفحة فارغة", "يبقى الموجز والمصادر والفهرس والكتابة والمراجعة مترابطين في مشروع واحد."), ("💾", "ذاكرة واستعادة للمشروع", "يمكن حفظ الشريط الجانبي والفهرس والنصوص وإعادة فتحها وتصديرها في CSV كامل."), ("🔎", "فحوص تحريرية في الوقت المناسب", "يتم التحقق من الاتساق والاكتمال والتكرار والجودة قبل التصدير."), ("📚", "مخطوطة جاهزة للعمل", "المعاينة والقارئ الصوتي وWord وPDF وتنسيق KDP تساعدك على الانتقال من المسودة إلى المخطوطة."))),
    "中文": ("Scrittore Site 的优势", "普通 AI 聊天可以协助写作。Scrittore Site 则将这种协助变成有序、可掌控的编辑项目。", (("🧭", "完整流程，而非空白页面", "简报、资料、目录、写作和审阅都在同一个项目中保持关联。"), ("💾", "记忆与项目恢复", "侧边栏、目录和文本可保存、重新打开并导出为完整 CSV。"), ("🔎", "适时的编辑检查", "导出前可检查连贯性、完整性、重复和质量。"), ("📚", "可继续打磨的书稿", "预览、语音阅读、Word、PDF 与 KDP 排版帮助你从草稿走向书稿。"))),
}

# Specifica breve e autonoma: chiarisce il vantaggio della memoria editoriale
# senza promettere un controllo automatico assoluto o allungare la home.
HOME_EDITORIAL_MEMORY_COPY = {
    "Italiano": ("🧠", "Memoria editoriale integrata", "Brief, indice e sezioni già create guidano ogni nuova parte del libro per mantenere coerenza e ridurre le ripetizioni."),
    "English": ("🧠", "Integrated editorial memory", "The brief, outline and written sections guide each new part of the book to maintain consistency and reduce repetition."),
    "Español": ("🧠", "Memoria editorial integrada", "El brief, el índice y las secciones ya creadas guían cada nueva parte del libro para mantener la coherencia y reducir las repeticiones."),
    "Français": ("🧠", "Mémoire éditoriale intégrée", "Le brief, le plan et les sections déjà rédigées guident chaque nouvelle partie du livre afin de préserver la cohérence et de réduire les répétitions."),
    "Deutsch": ("🧠", "Integriertes Redaktionsgedächtnis", "Briefing, Gliederung und bereits geschriebene Abschnitte leiten jeden neuen Teil des Buches an, damit es stimmig bleibt und Wiederholungen reduziert werden."),
    "Română": ("🧠", "Memorie editorială integrată", "Brief-ul, cuprinsul și secțiunile deja scrise ghidează fiecare parte nouă a cărții pentru a păstra coerența și a reduce repetițiile."),
    "Русский": ("🧠", "Встроенная редакторская память", "Бриф, план и уже написанные разделы направляют каждую новую часть книги, сохраняя связность и уменьшая повторы."),
    "العربية": ("🧠", "ذاكرة تحريرية مدمجة", "يوجّه الملخص والفهرس والأقسام المكتوبة مسبقاً كل جزء جديد من الكتاب للحفاظ على الاتساق وتقليل التكرار."),
    "中文": ("🧠", "集成编辑记忆", "简报、目录和已写好的章节会引导书中的每个新部分，以保持连贯并减少重复。"),
}

# Home pubblica: titoli brevi e riconoscibili. Le sezioni restano le stesse,
# ma il percorso è più leggibile sia su desktop sia su telefono.
HOME_SECTION_TITLES = {
    "Italiano": {"how": "Come funziona", "what": "Cosa puoi fare", "why": "Perché sceglierlo", "credits": "Crediti", "faq": "FAQ", "editor": "Editor professionale"},
    "English": {"how": "How it works", "what": "What you can do", "why": "Why choose it", "credits": "Credits", "faq": "FAQ", "editor": "Professional editor"},
    "Español": {"how": "Cómo funciona", "what": "Qué puedes hacer", "why": "Por qué elegirlo", "credits": "Créditos", "faq": "FAQ", "editor": "Editor profesional"},
    "Français": {"how": "Comment ça marche", "what": "Ce que vous pouvez faire", "why": "Pourquoi le choisir", "credits": "Crédits", "faq": "FAQ", "editor": "Éditeur professionnel"},
    "Deutsch": {"how": "So funktioniert es", "what": "Was Sie tun können", "why": "Warum wählen", "credits": "Credits", "faq": "FAQ", "editor": "Professioneller Editor"},
    "Română": {"how": "Cum funcționează", "what": "Ce poți face", "why": "De ce să îl alegi", "credits": "Credite", "faq": "FAQ", "editor": "Editor profesional"},
    "Русский": {"how": "Как это работает", "what": "Что вы можете делать", "why": "Почему выбрать", "credits": "Кредиты", "faq": "FAQ", "editor": "Профессиональный редактор"},
    "العربية": {"how": "كيف يعمل", "what": "ما الذي يمكنك فعله", "why": "لماذا تختاره", "credits": "الأرصدة", "faq": "الأسئلة الشائعة", "editor": "محرر احترافي"},
    "中文": {"how": "如何使用", "what": "你可以做什么", "why": "为什么选择它", "credits": "积分", "faq": "常见问题", "editor": "专业编辑器"},
}

# Cinque vantaggi concreti, mostrati in carte della stessa dimensione dentro
# la tendina: nessuna promessa assoluta e nessuna nuova funzione introdotta.
HOME_ADVANTAGE_CARDS = {
    "Italiano": (("💬", "Chat guidata", "Raccoglie la tua idea, pone le domande utili e prepara i campi della sidebar."), ("🧠", "Memoria editoriale", "Brief, indice e sezioni già create aiutano a mantenere coerenza e ridurre ripetizioni."), ("✍️", "Scrittura a sezioni", "Puoi creare, leggere e modificare una sezione alla volta oppure continuare l'intero libro."), ("🛡️", "Controlli KDP", "Completezza, copyright e checklist aiutano a rivedere il manoscritto prima dell'esportazione."), ("📄", "Export Word e PDF", "Scarica il manoscritto in formati pratici per revisione, impaginazione o pubblicazione.")),
    "English": (("💬", "Guided chat", "It gathers your idea, asks useful questions and prepares the sidebar fields."), ("🧠", "Editorial memory", "Your brief, outline and completed sections help preserve consistency and reduce repetition."), ("✍️", "Section-by-section writing", "Create, read and edit one section at a time, or continue with the whole book."), ("🛡️", "KDP checks", "Completeness, copyright and checklist tools help review the manuscript before export."), ("📄", "Word and PDF export", "Download your manuscript in practical formats for review, layout or publishing.")),
    "Español": (("💬", "Chat guiado", "Recoge tu idea, hace las preguntas útiles y prepara los campos de la barra lateral."), ("🧠", "Memoria editorial", "El brief, el índice y las secciones creadas ayudan a mantener la coherencia y reducir repeticiones."), ("✍️", "Escritura por secciones", "Crea, lee y modifica una sección cada vez o continúa con todo el libro."), ("🛡️", "Controles KDP", "Las herramientas de integridad, copyright y checklist ayudan a revisar antes de exportar."), ("📄", "Exportación Word y PDF", "Descarga el manuscrito en formatos prácticos para revisión, maquetación o publicación.")),
    "Français": (("💬", "Chat guidé", "Il recueille votre idée, pose les questions utiles et prépare les champs de la barre latérale."), ("🧠", "Mémoire éditoriale", "Le brief, le plan et les sections créées aident à préserver la cohérence et réduire les répétitions."), ("✍️", "Rédaction par sections", "Créez, lisez et modifiez une section à la fois ou poursuivez tout le livre."), ("🛡️", "Contrôles KDP", "Les outils de complétude, copyright et checklist aident à réviser avant l'export."), ("📄", "Export Word et PDF", "Téléchargez le manuscrit dans des formats pratiques pour révision, mise en page ou publication.")),
    "Deutsch": (("💬", "Geführter Chat", "Er sammelt Ihre Idee, stellt nützliche Fragen und bereitet die Felder der Seitenleiste vor."), ("🧠", "Redaktionsgedächtnis", "Briefing, Gliederung und erstellte Abschnitte helfen, die Kohärenz zu bewahren und Wiederholungen zu verringern."), ("✍️", "Abschnittsweises Schreiben", "Erstellen, lesen und bearbeiten Sie einen Abschnitt nach dem anderen oder schreiben Sie das ganze Buch weiter."), ("🛡️", "KDP-Prüfungen", "Vollständigkeit, Copyright und Checklisten helfen bei der Prüfung vor dem Export."), ("📄", "Word- und PDF-Export", "Laden Sie das Manuskript für Überarbeitung, Layout oder Veröffentlichung in praktischen Formaten herunter.")),
    "Română": (("💬", "Chat ghidat", "Colectează ideea ta, pune întrebările utile și pregătește câmpurile din bara laterală."), ("🧠", "Memorie editorială", "Brief-ul, cuprinsul și secțiunile create ajută la păstrarea coerenței și reducerea repetițiilor."), ("✍️", "Scriere pe secțiuni", "Creează, citește și modifică o secțiune pe rând sau continuă întreaga carte."), ("🛡️", "Controale KDP", "Instrumentele de completitudine, copyright și checklist ajută la verificarea manuscrisului înainte de export."), ("📄", "Export Word și PDF", "Descarcă manuscrisul în formate practice pentru revizie, machetare sau publicare.")),
    "Русский": (("💬", "Управляемый чат", "Он собирает вашу идею, задаёт полезные вопросы и подготавливает поля боковой панели."), ("🧠", "Редакторская память", "Бриф, план и созданные разделы помогают сохранить связность и сократить повторы."), ("✍️", "Написание по разделам", "Создавайте, читайте и редактируйте по одному разделу или продолжайте всю книгу."), ("🛡️", "Проверки KDP", "Инструменты полноты, авторских прав и чек-листы помогают проверить рукопись перед экспортом."), ("📄", "Экспорт Word и PDF", "Скачивайте рукопись в удобных форматах для редактуры, вёрстки или публикации.")),
    "العربية": (("💬", "دردشة موجّهة", "تجمع فكرتك وتطرح الأسئلة المفيدة وتجهّز حقول الشريط الجانبي."), ("🧠", "ذاكرة تحريرية", "يساعد الملخص والفهرس والأقسام المنشأة في الحفاظ على الاتساق وتقليل التكرار."), ("✍️", "كتابة حسب الأقسام", "أنشئ واقرأ وعدّل قسماً واحداً في كل مرة أو تابع الكتاب كاملاً."), ("🛡️", "فحوص KDP", "تساعد أدوات الاكتمال وحقوق النشر وقائمة التحقق في مراجعة المخطوطة قبل التصدير."), ("📄", "تصدير Word وPDF", "نزّل مخطوطتك بتنسيقات عملية للمراجعة أو التنسيق أو النشر.")),
    "中文": (("💬", "引导式聊天", "它会收集你的想法、提出有用的问题，并准备侧边栏字段。"), ("🧠", "编辑记忆", "简报、目录和已创建章节有助于保持连贯并减少重复。"), ("✍️", "分节写作", "可逐节创建、阅读和编辑，也可以继续整本书。"), ("🛡️", "KDP 检查", "完整性、版权和清单工具可在导出前帮助审阅书稿。"), ("📄", "Word 和 PDF 导出", "以实用格式下载书稿，用于审阅、排版或出版。")),
}

HOME_TRUST_STRIP = {
    "Italiano": ("50 crediti gratuiti", "Pagamenti protetti con Stripe", "Progetti salvabili", "Scrittura in più lingue"),
    "English": ("50 free credits", "Payments protected by Stripe", "Projects can be saved", "Writing in multiple languages"),
    "Español": ("50 créditos gratuitos", "Pagos protegidos con Stripe", "Proyectos guardables", "Escritura en varios idiomas"),
    "Français": ("50 crédits offerts", "Paiements protégés par Stripe", "Projets sauvegardables", "Rédaction en plusieurs langues"),
    "Deutsch": ("50 kostenlose Credits", "Zahlungen über Stripe geschützt", "Projekte speicherbar", "Schreiben in mehreren Sprachen"),
    "Română": ("50 credite gratuite", "Plăți protejate prin Stripe", "Proiecte salvabile", "Scriere în mai multe limbi"),
    "Русский": ("50 бесплатных кредитов", "Платежи защищены Stripe", "Проекты можно сохранять", "Написание на нескольких языках"),
    "العربية": ("50 رصيداً مجانياً", "مدفوعات محمية عبر Stripe", "مشاريع قابلة للحفظ", "الكتابة بلغات متعددة"),
    "中文": ("50 个免费积分", "Stripe 保护支付", "项目可保存", "支持多语言写作"),
}

# Menu di orientamento della home: porta alle sezioni già presenti senza
# introdurre nuove pagine né modificare login, crediti o flusso di acquisto.
HOME_NAVIGATION = {
    "Italiano": ("Percorso", "Funzioni", "Vantaggi", "Due cervelli", "Crediti", "FAQ", "Guide", "Instagram"),
    "English": ("How it works", "Features", "Benefits", "Two engines", "Credits", "FAQ", "Guides", "Instagram"),
    "Español": ("Cómo funciona", "Funciones", "Ventajas", "Dos motores", "Créditos", "FAQ", "Guías", "Instagram"),
    "Français": ("Parcours", "Fonctions", "Avantages", "Deux moteurs", "Crédits", "FAQ", "Guides", "Instagram"),
    "Deutsch": ("Ablauf", "Funktionen", "Vorteile", "Zwei Engines", "Credits", "FAQ", "Leitfäden", "Instagram"),
    "Română": ("Parcurs", "Funcții", "Avantaje", "Două motoare", "Credite", "FAQ", "Ghiduri", "Instagram"),
    "Русский": ("Как это работает", "Функции", "Преимущества", "Два движка", "Кредиты", "FAQ", "Руководства", "Instagram"),
    "العربية": ("المسار", "الوظائف", "المزايا", "محركان", "الأرصدة", "الأسئلة", "الأدلة", "Instagram"),
    "中文": ("使用流程", "功能", "优势", "双引擎", "积分", "常见问题", "指南", "Instagram"),
}

HOME_STORE_LABELS = {
    "Italiano": "Il nostro Store", "English": "Our Store",
    "Español": "Nuestra tienda", "Français": "Notre boutique",
    "Deutsch": "Unser Shop", "Română": "Magazinul nostru",
    "Русский": "Наш магазин", "العربية": "متجرنا", "中文": "我们的商店",
}
HOME_MENU_LABELS = {
    "Italiano": "Menu", "English": "Menu", "Español": "Menú",
    "Français": "Menu", "Deutsch": "Menü", "Română": "Meniu",
    "Русский": "Меню", "العربية": "القائمة", "中文": "菜单",
}

# Libro interattivo della home: si apre al passaggio del mouse (o al tocco) e
# "scrive" la prima pagina. Righe brevi: ogni riga deve stare in mezza pagina.
HOME_INTERACTIVE_BOOK = {
    "Italiano": {"h2": "Il tuo libro prende forma", "hint": "Passa il mouse sul libro (o toccalo) per aprirlo", "cover": "Il tuo libro", "cover_sub": "scritto con Scrittore.site", "index": "Indice", "items": ("1. L'idea", "2. Il progetto", "3. La stesura", "4. La pubblicazione"), "chapter": "Capitolo 1", "chapter_title": "L'idea", "lines": ("Tutto comincia da un'idea.", "Una frase, un ricordo,", "una domanda che non ti", "lascia dormire. Ora puoi", "trasformarla in un libro.")},
    "English": {"h2": "Watch your book take shape", "hint": "Hover over the book (or tap it) to open it", "cover": "Your book", "cover_sub": "written with Scrittore.site", "index": "Contents", "items": ("1. The idea", "2. The plan", "3. The writing", "4. Publishing"), "chapter": "Chapter 1", "chapter_title": "The idea", "lines": ("It all starts with an idea.", "A sentence, a memory,", "a question that keeps you", "awake at night. Now you", "can turn it into a book.")},
    "Español": {"h2": "Tu libro toma forma", "hint": "Pasa el ratón sobre el libro (o tócalo) para abrirlo", "cover": "Tu libro", "cover_sub": "escrito con Scrittore.site", "index": "Índice", "items": ("1. La idea", "2. El proyecto", "3. La escritura", "4. La publicación"), "chapter": "Capítulo 1", "chapter_title": "La idea", "lines": ("Todo empieza con una idea.", "Una frase, un recuerdo,", "una pregunta que no te", "deja dormir. Ahora puedes", "convertirla en un libro.")},
    "Français": {"h2": "Votre livre prend forme", "hint": "Survolez le livre (ou touchez-le) pour l’ouvrir", "cover": "Votre livre", "cover_sub": "écrit avec Scrittore.site", "index": "Sommaire", "items": ("1. L’idée", "2. Le projet", "3. L’écriture", "4. La publication"), "chapter": "Chapitre 1", "chapter_title": "L’idée", "lines": ("Tout commence par une idée.", "Une phrase, un souvenir,", "une question qui vous", "empêche de dormir. Faites-", "en enfin un livre.")},
    "Deutsch": {"h2": "Ihr Buch nimmt Gestalt an", "hint": "Fahren Sie mit der Maus über das Buch (oder tippen Sie es an), um es zu öffnen", "cover": "Ihr Buch", "cover_sub": "geschrieben mit Scrittore.site", "index": "Inhalt", "items": ("1. Die Idee", "2. Das Konzept", "3. Das Schreiben", "4. Veröffentlichen"), "chapter": "Kapitel 1", "chapter_title": "Die Idee", "lines": ("Alles beginnt mit einer Idee.", "Ein Satz, eine Erinnerung,", "eine Frage, die Sie nicht", "schlafen lässt. Jetzt wird", "daraus ein Buch.")},
    "Română": {"h2": "Cartea ta prinde contur", "hint": "Treci cu mouse-ul peste carte (sau atinge-o) ca s-o deschizi", "cover": "Cartea ta", "cover_sub": "scrisă cu Scrittore.site", "index": "Cuprins", "items": ("1. Ideea", "2. Proiectul", "3. Scrierea", "4. Publicarea"), "chapter": "Capitolul 1", "chapter_title": "Ideea", "lines": ("Totul începe cu o idee.", "O frază, o amintire,", "o întrebare care nu te", "lasă să dormi. Acum o poți", "transforma într-o carte.")},
    "Русский": {"h2": "Ваша книга обретает форму", "hint": "Наведите курсор на книгу (или коснитесь её), чтобы открыть", "cover": "Ваша книга", "cover_sub": "написана со Scrittore.site", "index": "Оглавление", "items": ("1. Идея", "2. Замысел", "3. Текст", "4. Публикация"), "chapter": "Глава 1", "chapter_title": "Идея", "lines": ("Всё начинается с идеи.", "Фраза, воспоминание,", "вопрос, который не даёт", "уснуть. Теперь из него", "может выйти книга.")},
    "العربية": {"h2": "كتابك يتشكّل أمامك", "hint": "مرّر الفأرة فوق الكتاب (أو المسه) لفتحه", "cover": "كتابك", "cover_sub": "مكتوب مع Scrittore.site", "index": "الفهرس", "items": ("1. الفكرة", "2. المشروع", "3. الكتابة", "4. النشر"), "chapter": "الفصل 1", "chapter_title": "الفكرة", "lines": ("كل شيء يبدأ بفكرة.", "جملة، أو ذكرى،", "أو سؤال لا يدعك", "تنام. الآن يمكنك", "أن تحوّلها إلى كتاب.")},
    "中文": {"h2": "看你的书慢慢成形", "hint": "将鼠标移到书上（或轻触）即可打开", "cover": "你的书", "cover_sub": "用 Scrittore.site 写成", "index": "目录", "items": ("1. 灵感", "2. 规划", "3. 写作", "4. 出版"), "chapter": "第一章", "chapter_title": "灵感", "lines": ("一切都始于一个想法。", "一句话，一段回忆，", "一个让你彻夜难眠", "的问题。现在，你可以", "把它写成一本书。")},
}


# Guide PDF della sola area riservata. Sono disponibili in entrambe le lingue
# indipendentemente dalla lingua scelta nella home, così ogni visitatore può
# scaricare la versione che preferisce.
HOME_GUIDES_COPY = {
    "Italiano": ("Guide dell'area riservata", "Scarica gratuitamente la guida completa. Le due versioni sono separate: scegli quella nella lingua che preferisci.", "📄 Scarica la guida in italiano (PDF)", "📄 Download the English guide (PDF)"),
    "English": ("Private Area Guides", "Download the complete guide for free. The two versions are separate: choose the language you prefer.", "📄 Download the Italian guide (PDF)", "📄 Download the English guide (PDF)"),
    "Español": ("Guías del área privada", "Descarga gratis la guía completa. Las dos versiones son independientes: elige el idioma que prefieras.", "📄 Descargar la guía en italiano (PDF)", "📄 Descargar la guía en inglés (PDF)"),
    "Français": ("Guides de l'espace privé", "Téléchargez gratuitement le guide complet. Les deux versions sont séparées : choisissez la langue de votre choix.", "📄 Télécharger le guide en italien (PDF)", "📄 Télécharger le guide en anglais (PDF)"),
    "Deutsch": ("Leitfäden zum privaten Bereich", "Laden Sie den vollständigen Leitfaden kostenlos herunter. Beide Sprachversionen stehen getrennt bereit.", "📄 Italienischen Leitfaden herunterladen (PDF)", "📄 Englischen Leitfaden herunterladen (PDF)"),
    "Română": ("Ghiduri pentru zona privată", "Descarcă gratuit ghidul complet. Cele două versiuni sunt separate: alege limba preferată.", "📄 Descarcă ghidul în italiană (PDF)", "📄 Descarcă ghidul în engleză (PDF)"),
    "Русский": ("Руководства по личному кабинету", "Скачайте полное руководство бесплатно. Версии на двух языках доступны отдельно.", "📄 Скачать руководство на итальянском (PDF)", "📄 Скачать руководство на английском (PDF)"),
    "العربية": ("أدلة المنطقة الخاصة", "نزّل الدليل الكامل مجاناً. النسختان منفصلتان، لذا اختر اللغة المناسبة لك.", "📄 تنزيل الدليل الإيطالي (PDF)", "📄 تنزيل الدليل الإنجليزي (PDF)"),
    "中文": ("私密区域指南", "可免费下载完整指南。两个语言版本分别提供，请选择所需语言。", "📄 下载意大利语指南（PDF）", "📄 下载英语指南（PDF）"),
}

HOME_GUIDE_FILES = {
    "italian": "scrittore-site-guida-area-riservata-italiano.pdf",
    "english": "scrittore-site-private-area-guide-english.pdf",
}


def _public_guide_link(filename: str) -> str:
    """Indirizzo statico della guida, con un numero di versione legato al file.

    Il numero cambia quando il PDF viene rigenerato, così il browser non
    mostra una copia vecchia rimasta in cache.
    """
    percorso = Path(__file__).resolve().parent / "static" / filename
    if not percorso.is_file():
        return ""
    versione = int(percorso.stat().st_mtime) % 10_000_000 + percorso.stat().st_size
    return f"app/static/{filename}?v={versione}"


# Messaggio visibile nella home pubblica: la lingua scelta dall'utente viene
# usata dall'editor, dall'indice, dalla chat guidata e dalla stesura.
HOME_LANGUAGE_HIGHLIGHT = {
    "Italiano": ("🌍 Scrivi il tuo libro nella tua lingua", "Scrittore Site lavora in italiano, inglese, spagnolo, francese, tedesco, rumeno, russo, arabo e cinese. Scegli la lingua del progetto e l'editor la segue dall'indice alla stesura."),
    "English": ("🌍 Write your book in your language", "Scrittore Site works in Italian, English, Spanish, French, German, Romanian, Russian, Arabic and Chinese. Choose your project language and the editor follows it from outline to manuscript."),
    "Español": ("🌍 Escribe tu libro en tu idioma", "Scrittore Site trabaja en italiano, inglés, español, francés, alemán, rumano, ruso, árabe y chino. Elige el idioma del proyecto y el editor lo sigue desde el índice hasta el manuscrito."),
    "Français": ("🌍 Écrivez votre livre dans votre langue", "Scrittore Site fonctionne en italien, anglais, espagnol, français, allemand, roumain, russe, arabe et chinois. Choisissez la langue du projet : l’éditeur la suit du plan au manuscrit."),
    "Deutsch": ("🌍 Schreiben Sie Ihr Buch in Ihrer Sprache", "Scrittore Site arbeitet auf Italienisch, Englisch, Spanisch, Französisch, Deutsch, Rumänisch, Russisch, Arabisch und Chinesisch. Wählen Sie die Projektsprache – der Editor folgt ihr von der Gliederung bis zum Manuskript."),
    "Română": ("🌍 Scrie-ți cartea în limba ta", "Scrittore Site funcționează în italiană, engleză, spaniolă, franceză, germană, română, rusă, arabă și chineză. Alege limba proiectului, iar editorul o urmează de la cuprins la manuscris."),
    "Русский": ("🌍 Пишите книгу на своём языке", "Scrittore Site работает на итальянском, английском, испанском, французском, немецком, румынском, русском, арабском и китайском. Выберите язык проекта — редактор использует его от структуры до рукописи."),
    "العربية": ("🌍 اكتب كتابك بلغتك", "يعمل Scrittore Site بالإيطالية والإنجليزية والإسبانية والفرنسية والألمانية والرومانية والروسية والعربية والصينية. اختر لغة المشروع وسيتبعها المحرر من الفهرس إلى المخطوطة."),
    "中文": ("🌍 用你的语言写书", "Scrittore Site 支持意大利语、英语、西班牙语、法语、德语、罗马尼亚语、俄语、阿拉伯语和中文。选择项目语言，编辑器会从目录到书稿全程遵循该语言。"),
}


# Home "inchiostro e oro": testi nuovi della home nelle 9 lingue.
HOME_LANGUAGE_CODES = {
    "Italiano": "IT", "English": "EN", "Español": "ES", "Français": "FR", "Deutsch": "DE",
    "Română": "RO", "Русский": "RU", "العربية": "AR", "中文": "ZH",
}
HOME_NUOVA_COPY = {
    "Italiano": {"kicker": "Scrittura editoriale con AI · 9 lingue", "consigliato": "Consigliato",
                 "stima_con": "Calcola le stime con:", "finale_titolo": "Il tuo libro può <em>cominciare oggi.</em>",
                 "finale_testo": "50 crediti gratuiti per provare indice e prime sezioni. Nessuna carta richiesta."},
    "English": {"kicker": "AI-powered book writing · 9 languages", "consigliato": "Recommended",
                "stima_con": "Estimate with:", "finale_titolo": "Your book can <em>start today.</em>",
                "finale_testo": "50 free credits to try the outline and first sections. No card required."},
    "Español": {"kicker": "Escritura editorial con IA · 9 idiomas", "consigliato": "Recomendado",
                "stima_con": "Calcular con:", "finale_titolo": "Tu libro puede <em>empezar hoy.</em>",
                "finale_testo": "50 créditos gratis para probar el índice y las primeras secciones. Sin tarjeta."},
    "Français": {"kicker": "Écriture éditoriale avec l’IA · 9 langues", "consigliato": "Recommandé",
                 "stima_con": "Estimer avec :", "finale_titolo": "Votre livre peut <em>commencer aujourd’hui.</em>",
                 "finale_testo": "50 crédits gratuits pour essayer le plan et les premières sections. Sans carte bancaire."},
    "Deutsch": {"kicker": "Redaktionelles Schreiben mit KI · 9 Sprachen", "consigliato": "Empfohlen",
                "stima_con": "Schätzen mit:", "finale_titolo": "Ihr Buch kann <em>heute beginnen.</em>",
                "finale_testo": "50 Gratis-Credits, um Gliederung und erste Abschnitte zu testen. Keine Karte nötig."},
    "Română": {"kicker": "Scriere editorială cu AI · 9 limbi", "consigliato": "Recomandat",
               "stima_con": "Estimează cu:", "finale_titolo": "Cartea ta poate <em>începe azi.</em>",
               "finale_testo": "50 de credite gratuite pentru a încerca cuprinsul și primele secțiuni. Fără card."},
    "Русский": {"kicker": "Редакторское письмо с ИИ · 9 языков", "consigliato": "Рекомендуем",
                "stima_con": "Считать для:", "finale_titolo": "Ваша книга может <em>начаться сегодня.</em>",
                "finale_testo": "50 бесплатных кредитов, чтобы попробовать оглавление и первые разделы. Карта не нужна."},
    "العربية": {"kicker": "كتابة تحريرية بالذكاء الاصطناعي · 9 لغات", "consigliato": "موصى به",
                "stima_con": "احسب التقديرات باستخدام:", "finale_titolo": "يمكن أن <em>يبدأ كتابك اليوم.</em>",
                "finale_testo": "50 رصيداً مجانياً لتجربة الفهرس والأقسام الأولى. لا حاجة إلى بطاقة."},
    "中文": {"kicker": "AI 编辑式写作 · 9 种语言", "consigliato": "推荐",
             "stima_con": "按以下引擎估算：", "finale_titolo": "你的书<em>今天就可以开始。</em>",
             "finale_testo": "50 个免费积分，可试用目录和前几节。无需银行卡。"},
}


def _lingua_home_da_url() -> None:
    """Il menu delle lingue è fatto di link (?lang=EN): imposta la lingua della home."""
    try:
        codice = str(st.query_params.get("lang", "") or "").strip().upper()
    except Exception:
        return
    if not codice:
        return
    for lingua, sigla in HOME_LANGUAGE_CODES.items():
        if sigla == codice:
            st.session_state["commercial_home_language"] = lingua
            break
    try:
        del st.query_params["lang"]
    except Exception:
        pass


def _link_home(**parametri: str) -> str:
    """Link della home che conserva lingua e codice invito (servono dopo il ricaricamento)."""
    valori = {"lang": HOME_LANGUAGE_CODES.get(st.session_state.get("commercial_home_language", "Italiano"), "IT")}
    invito = st.session_state.get("commercial_pending_referral_code", "")
    if invito:
        valori["ref"] = invito
    valori.update(parametri)
    from urllib.parse import urlencode
    return "?" + urlencode(valori)


def _landing_page_v2() -> None:
    """Home pubblica "inchiostro e oro", identica all'anteprima approvata."""
    from html import escape

    from home_page import build_home_html

    base = Path(__file__).resolve().parent
    css = base / "assets" / "home_v2.css"
    if css.is_file():
        st.markdown(f"<style>{css.read_text(encoding='utf-8')}</style>", unsafe_allow_html=True)

    _lingua_home_da_url()
    if st.session_state.get("commercial_home_language") not in HOME_COPY:
        st.session_state["commercial_home_language"] = "Italiano"
    lingua = st.session_state["commercial_home_language"]

    # I link "Inizia gratis" e "Accedi" portano ?azione=...; con lo script
    # attivo premono invece questi pulsanti nascosti, senza ricaricare.
    try:
        azione = str(st.query_params.get("azione", "") or "")
    except Exception:
        azione = ""
    if azione in ("registrati", "accedi"):
        try:
            del st.query_params["azione"]
        except Exception:
            pass
        st.session_state["commercial_show_auth"] = True
        st.session_state["commercial_auth_hint"] = "signup" if azione == "registrati" else "login"
        st.rerun()
    nascosto_a, nascosto_b = st.columns(2)
    with nascosto_a:
        if st.button("registrati", key="ss2_registrati"):
            st.session_state["commercial_show_auth"] = True
            st.session_state["commercial_auth_hint"] = "signup"
            st.rerun()
    with nascosto_b:
        if st.button("accedi", key="ss2_accedi"):
            st.session_state["commercial_show_auth"] = True
            st.session_state["commercial_auth_hint"] = "login"
            st.rerun()

    H = HOME_COPY[lingua]
    C = HOME_BODY_COPY[lingua]
    A = HOME_AI_ENGINES_COPY[lingua]
    J = HOME_IDEA_TO_BOOK_COPY[lingua]
    NU = HOME_NUOVA_COPY[lingua]
    righe_titolo = HOME_EDITORIAL_HEADLINES[lingua].split("<br>", 1)
    titolo = escape(righe_titolo[0]) + (f"<br><em>{escape(righe_titolo[1])}</em>" if len(righe_titolo) > 1 else "")
    nomi_pacchetti = HOME_PACKAGE_NAMES[lingua]
    pacchetti = []
    for posizione, (chiave, pacchetto) in enumerate(PACKAGES.items()):
        pro, eco = PACKAGE_ENGINE_BOOKS.get(chiave, (0, 0))
        pacchetti.append({
            "nome": nomi_pacchetti[posizione],
            "prezzo": f"{pacchetto['amount_cents'] / 100:.0f} €" if pacchetto["amount_cents"] % 100 == 0
            else f"{pacchetto['amount_cents'] / 100:.2f} €".replace(".", ","),
            "crediti": f"{pacchetto['credits']:,}".replace(",", "."),
            "pro": pro, "eco": eco, "consigliato": chiave == "creator_375",
        })
    faq_titolo, _faq_sotto, faq_voci = HOME_FAQ_COPY[lingua]
    guida_titolo, guida_testo, etichetta_it, etichetta_en = HOME_GUIDES_COPY[lingua]
    T2 = __import__("home_page_copy").HOME_V2_COPY[lingua]
    guide = [
        (etichetta_it.replace("📄", "").strip(), T2["guida_it_sub"], _public_guide_link(HOME_GUIDE_FILES["italian"]),
         f"Guida-area-riservata-Scrittore-Site-Italiano-v{COMMERCIAL_VERSION}.pdf"),
        (etichetta_en.replace("📄", "").strip(), T2["guida_en_sub"], _public_guide_link(HOME_GUIDE_FILES["english"]),
         f"Scrittore-Site-Private-Area-Guide-English-v{COMMERCIAL_VERSION}.pdf"),
    ]
    dati = {
        "nav": HOME_NAVIGATION[lingua], "community": C["community"], "store": HOME_STORE_LABELS[lingua],
        "menu": HOME_MENU_LABELS[lingua], "etichetta_lingua": H["language"], "sigla": HOME_LANGUAGE_CODES[lingua],
        "lingue": [(nome, sigla, _link_home(lang=sigla)) for nome, sigla in HOME_LANGUAGE_CODES.items()],
        "link_registrati": _link_home(azione="registrati"), "link_accedi": _link_home(azione="accedi"),
        "kicker": NU["kicker"], "titolo": titolo, "sottotitolo": J["subtitle"],
        "inizia": H["start"], "accedi": H["login"], "libro": HOME_INTERACTIVE_BOOK[lingua],
        "fiducia": HOME_TRUST_STRIP[lingua], "slide": HOME_SLIDES[lingua]["slide"],
        "prec": HOME_SLIDES[lingua]["prec"], "succ": HOME_SLIDES[lingua]["succ"],
        "vantaggi": HOME_ADVANTAGE_CARDS[lingua],
        "cervelli": {"titolo": A[0], "pro_nome": A[2], "pro_testo": A[3], "pro_costo": A[4],
                     "eco_nome": A[5], "eco_testo": A[6], "eco_costo": A[7], "nota": A[8] if len(A) > 8 else ""},
        "pacchetti": pacchetti, "consigliato": NU["consigliato"],
        "nota_stime": HOME_ENGINE_ESTIMATE_COPY[lingua][2],
        "faq_titolo": faq_titolo, "faq": [*faq_voci, *HOME_FAQ_EXTRA[lingua]],
        "guide_titolo": guida_titolo, "guide_testo": guida_testo, "guide": guide,
        "finale_titolo": NU["finale_titolo"], "finale_testo": NU["finale_testo"],
        "versione": f"{C['version']} {COMMERCIAL_VERSION}",
    }
    st.markdown(build_home_html(lingua, dati), unsafe_allow_html=True)
    js = base / "assets" / "home_v2.js"
    if js.is_file():
        components.html(f"<script>{js.read_text(encoding='utf-8')}</script>", height=0)


def _landing_page() -> None:
    """Pagina di ingresso pubblica: compare prima dell'accesso."""
    # Nuova home "inchiostro e oro". La versione precedente (qui sotto) resta
    # disponibile come riserva con il segreto HOME_CLASSICA = "1".
    if _secret("HOME_CLASSICA", "").strip() not in ("1", "true", "si", "sì"):
        _landing_page_v2()
        return
    st.markdown(
        """
        <style>
          .stApp, [data-testid="stAppViewContainer"] {background:radial-gradient(circle at 86% 8%,rgba(15,107,185,.5),transparent 27%),radial-gradient(circle at 13% 69%,rgba(13,83,145,.35),transparent 31%),linear-gradient(135deg,#030b15 0%,#071a2d 48%,#092540 100%) !important; color:#e7f2ff}
          section.main > div.block-container {max-width:1380px !important; padding:0 2.4rem 4.4rem !important}
          [data-testid="stHorizontalBlock"]:has([data-testid="stSelectbox"]) {margin-top:-.72rem !important; margin-bottom:.1rem !important}
          [data-testid="stHorizontalBlock"]:has([data-testid="stSelectbox"]) [data-testid="stSelectbox"] {margin-top:0 !important}
          .ss-hero-copy {padding:2.35rem 1.05rem 1rem 1.35rem; color:#102a43}
          .ss-kicker {font-weight:800; font-size:1.03rem; color:#1689e8; margin-bottom:1.1rem; letter-spacing:.01em}
          .ss-version {display:inline-block; margin:0 0 .75rem; padding:.28rem .55rem; border-radius:99px;
            background:#eaf4fc; border:1px solid #bfdbf0; color:#486581; font-size:.72rem; font-weight:800}
          .ss-title {font-family:Georgia,serif; font-size:clamp(4.65rem,7.3vw,7.8rem); margin:0; color:#cf3345; line-height:.86; letter-spacing:-.075em; text-shadow:0 2px 0 rgba(255,255,255,.8)}
          .ss-title-line {width:58px; height:5px; background:#1689e8; border-radius:99px; margin:1.28rem 0}
          .ss-headline {font-family:Georgia,serif; font-size:clamp(2rem,3.05vw,3.1rem); font-weight:800; line-height:1.1; color:#102a43; margin:0 0 1rem; letter-spacing:-.035em}
          .ss-subtitle {font-size:1.08rem; max-width:555px; margin:0; color:#486581; line-height:1.6}
          .ss-bonus {display:inline-block; margin:1.3rem 0 .85rem; padding:.62rem .9rem; border-radius:9px;
            font-size:1rem; font-weight:850; color:#9a3412; background:#ffedd5; border:1px solid #fdba74}
          /* Anteprima hero: è una presentazione visiva fissa, non apre una
             lightbox e non sottrae spazio ai pulsanti di accesso. */
          [data-testid="stHorizontalBlock"]:has(.ss-hero-copy) > div:nth-child(2) [data-testid="stImage"] img {
            pointer-events:none !important; cursor:default !important; user-select:none !important;
            border-radius:22px !important; border:1px solid rgba(125,211,252,.6) !important;
            box-shadow:0 24px 52px rgba(3,20,36,.38),0 0 0 7px rgba(14,116,185,.13) !important;
          }
          .ss-editor-badge {display:inline-flex; align-items:center; gap:.4rem; margin:.45rem 0 .7rem .55rem;
            padding:.34rem .7rem; border:1px solid rgba(125,211,252,.55); border-radius:999px;
            background:linear-gradient(135deg,rgba(7,51,80,.94),rgba(11,91,133,.88)); color:#e9f8ff;
            font-size:.78rem; font-weight:850; letter-spacing:.02em; box-shadow:0 7px 18px rgba(0,0,0,.22)}
          [data-testid="stHorizontalBlock"]:has(.ss-hero-copy) > div:first-child [data-testid="stImage"],
          [data-testid="stHorizontalBlock"]:has(.ss-hero-copy) > div:first-child [data-testid="stImage"] img,
          [data-testid="stHorizontalBlock"]:has(.ss-hero-copy) > div:first-child [data-testid="stImage"] figure {background:transparent !important}
          [data-testid="stHorizontalBlock"]:has(.ss-hero-copy) > div:first-child [data-testid="stImage"] img {mix-blend-mode:screen !important}
          .ss-quick-nav {position:sticky; top:.65rem; z-index:20; display:flex; justify-content:center; gap:.35rem; flex-wrap:wrap;
            max-width:900px; margin:.35rem auto 1.25rem; padding:.5rem; border:1px solid rgba(191,219,240,.9); border-radius:16px;
            background:rgba(255,255,255,.9); box-shadow:0 9px 21px rgba(20,77,120,.11); backdrop-filter:blur(10px)}
          .ss-quick-nav a {display:inline-flex; align-items:center; gap:.32rem; padding:.36rem .64rem; border-radius:999px; color:#174a73 !important; text-decoration:none !important;
            font-size:.82rem; font-weight:800}.ss-quick-nav a:hover {background:#e0f2fe; color:#1269ae !important}
          .ss-instagram-link svg {width:.95rem; height:.95rem; flex:0 0 auto}.ss-instagram-link:hover {color:#e1306c !important}
          .ss-languages-hero {max-width:1120px; margin:.5rem auto 1rem; padding:.85rem 1.25rem; text-align:center;
            border:1px solid #0284c7; border-radius:20px; background:linear-gradient(135deg,#0369a1 0%,#0ea5e9 56%,#38bdf8 100%);
            box-shadow:0 15px 32px rgba(2,132,199,.28)}
          .ss-languages-hero b {display:block; color:#fff; font-size:clamp(1.12rem,1.7vw,1.45rem); margin-bottom:.25rem; font-weight:900; letter-spacing:-.02em}
          .ss-languages-hero span {display:block; max-width:920px; margin:0 auto; color:#effaff; line-height:1.45; font-size:.9rem; font-weight:600}
          .ss-section {max-width:1080px; margin:2.75rem auto .65rem; text-align:center}
          .ss-section h2 {font-size:clamp(1.45rem,2vw,1.85rem); margin-bottom:.2rem; color:#102a43; letter-spacing:-.035em}
          .ss-card {background:linear-gradient(155deg,#fff,#f7fbff); border:1px solid #d3e4f2;
            border-radius:16px; padding:1.15rem 1rem; min-height:112px; box-shadow:0 9px 20px rgba(20,77,120,.055)}
          .ss-card {text-align:center}
          .ss-card h3 {margin:0 0 .34rem; color:#1269ae; font-size:1rem}
          .ss-card p {margin:0; font-size:.9rem; line-height:1.35}
          .ss-package-card {min-height:226px; padding:1.2rem .95rem}.ss-package-card p {margin:.32rem 0; line-height:1.42}
          .ss-package-engine {display:block; margin-top:.58rem; padding-top:.52rem; border-top:1px solid #d9e5f0; color:#174a73; font-size:.78rem; line-height:1.45}
          .ss-price {font-size:1.35rem; font-weight:800; color:#1269ae; margin:.15rem 0}
          .ss-muted {color:#486581; text-align:center; margin:.1rem auto .75rem; max-width:720px; font-size:.94rem}
          .ss-step {background:#fff; border:1px solid #d9e5f0; border-radius:13px; padding:1.15rem 1.05rem;
            min-height:150px; text-align:center; font-size:1rem; line-height:1.48}
          .ss-step strong {display:block; color:#1269ae; margin-bottom:.3rem; font-size:1.18rem}
          .ss-feature {background:transparent; border:0; border-top:1px solid #cbd9e6; border-radius:0; padding:1rem .3rem;
            min-height:100px; box-shadow:none}
          .ss-feature strong {display:block; color:#102a43; font-size:1rem; margin-bottom:.3rem}
          .ss-feature p {margin:0; color:#486581; font-size:.9rem; line-height:1.38}
          .ss-priority-grid {display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:.8rem 0 1.4rem}
          .ss-priority {position:relative;overflow:hidden;background:linear-gradient(145deg,#ffffff,#f2f8fd);border:1px solid #c8ddeb;border-radius:16px;padding:1rem .9rem;min-height:174px;box-shadow:0 8px 18px rgba(20,77,120,.07);text-align:center}
          .ss-priority::after {content:'';position:absolute;width:105px;height:105px;border-radius:50%;right:-33px;bottom:-45px;background:rgba(22,137,232,.10)}
          .ss-priority-icon {font-size:1.45rem;margin-bottom:.42rem}.ss-priority b {display:block;color:#102a43;font-size:1rem;margin-bottom:.32rem}.ss-priority p {position:relative;z-index:1;margin:0;color:#486581;line-height:1.38;font-size:.86rem}
          .ss-priority-tag {display:inline-block;margin-top:.55rem;padding:.2rem .44rem;border-radius:99px;background:#e0f2fe;color:#1269ae;font-weight:800;font-size:.68rem}
          /* Un solo percorso numerato, senza icone e badge ripetuti. */
          #ss-percorso .ss-priority-grid {counter-reset:ss-home-step}
          #ss-percorso .ss-priority {counter-increment:ss-home-step;padding-top:2.8rem}
          #ss-percorso .ss-priority:before {content:counter(ss-home-step);position:absolute;
            top:.85rem;left:1.1rem;color:#8bdcff;font:700 1.1rem/1 Georgia,serif}
          .ss-feature-group {background:rgba(255,255,255,.64);border:1px solid #d9e5f0;border-radius:14px;padding:1.1rem 1.05rem;height:100%;text-align:center}
          .ss-feature-group h3 {margin:0 0 .42rem;color:#1269ae;font-size:1.06rem}.ss-feature-group p {margin:.42rem 0;color:#486581;font-size:.9rem;line-height:1.38}
          .ss-language-wrap {max-width:1500px; margin:0 auto -2.3rem; display:flex; justify-content:flex-end}
          .ss-creator {display:flex; align-items:center; gap:1rem; min-height:145px; padding:1rem 1.15rem; background:#fff; border:1px solid #d9e5f0; border-radius:13px; box-shadow:0 8px 22px rgba(20,77,120,.055)}
          .ss-creator-icon {flex:0 0 92px; height:105px; display:flex; align-items:center; justify-content:center; color:#fff; font-size:2.6rem; border-radius:8px 16px 12px 8px; background:linear-gradient(145deg,#164c75,#0b263e); box-shadow:7px 7px 0 rgba(22,137,232,.15)}
          .ss-creator-icon.recipe {background:linear-gradient(145deg,#9c5b31,#e0a250)} .ss-creator-icon.story {background:linear-gradient(145deg,#0c1d31,#2c4d6f)}
          .ss-creator-copy {min-width:0}.ss-creator-copy b {display:block; color:#102a43; font-size:1.08rem; margin-bottom:.48rem}.ss-creator-copy p {margin:0; color:#486581; line-height:1.42; font-size:.94rem}.ss-creator-arrow {margin-left:auto; color:#1689e8; font-size:1.6rem}
          .ss-proof {margin:1.25rem .2rem 1.2rem .15rem; padding:1.35rem; border-radius:18px;
            background:linear-gradient(135deg,#071728 0%,#0b2642 58%,#133c62 100%); color:#e0f2fe;
            box-shadow:0 22px 46px rgba(15,23,42,.27); border:1px solid rgba(125,211,252,.16)}
          .ss-proof-top {display:flex; gap:.45rem; align-items:center; padding:0 0 .8rem;
            border-bottom:1px solid rgba(255,255,255,.16); font-size:.9rem; color:#bae6fd}
          .ss-dot {width:10px; height:10px; border-radius:50%; background:#fb7185; display:inline-block}
          .ss-dot:nth-child(2) {background:#fbbf24}.ss-dot:nth-child(3) {background:#4ade80}
          .ss-proof-label {margin-left:auto; font-size:.72rem; border:1px solid rgba(125,211,252,.45); padding:.2rem .48rem; border-radius:99px}
          .ss-proof-grid {display:grid; grid-template-columns:43% 1fr; gap:1.05rem; padding-top:1.1rem; text-align:center}
          .ss-proof-index,.ss-proof-page {border-radius:12px; padding:1.05rem; background:rgba(255,255,255,.075)}
          .ss-proof-index b {display:block; color:#f9a8d4; margin-bottom:.55rem}
          .ss-proof-index span {display:block; padding:.32rem 0; border-bottom:1px solid rgba(255,255,255,.09); font-size:.84rem}
          .ss-proof-index .active {margin:.35rem -.35rem; padding:.42rem .35rem; background:rgba(45,212,191,.18); border-left:3px solid #5eead4; border-radius:5px; color:#fff}
          .ss-proof-book {position:relative; min-height:385px; display:flex; align-items:center; justify-content:center; gap:0; padding:1rem .25rem; border-radius:12px; overflow:hidden; background:radial-gradient(circle at 18% 10%,rgba(125,211,252,.16),transparent 38%),linear-gradient(145deg,#102f4c,#071728); box-shadow:inset 0 0 35px rgba(0,0,0,.3)}
          .ss-book-page {position:relative; width:46%; height:78%; padding:1.55rem .5rem; display:flex; flex-direction:column; align-items:center; justify-content:center; text-align:center; color:#2d3748; background:linear-gradient(135deg,#fffdf6,#e8dfcf); box-shadow:0 9px 22px rgba(0,0,0,.36)}
          .ss-book-page small {color:#4a5568; font-family:Georgia,serif; font-size:.68rem; margin-bottom:1.4rem}.ss-book-page b {font:700 1.1rem/1.38 Georgia,serif; max-width:115px}
          .ss-book-left {border-radius:10px 2px 2px 18px; transform:perspective(440px) rotateY(13deg) rotateZ(-2deg)}
          .ss-book-right {border-radius:2px 10px 18px 2px; transform:perspective(440px) rotateY(-13deg) rotateZ(2deg)}
          .ss-book-page:after {content:''; position:absolute; left:18%; right:18%; bottom:20%; height:1px; background:#b9ad98; box-shadow:0 -15px 0 #cfc3ae,0 -30px 0 #cfc3ae,0 -45px 0 #cfc3ae}
          .ss-proof-toolbar {display:flex; gap:.42rem; align-items:center; margin-bottom:.8rem; flex-wrap:wrap}
          .ss-proof-pill {font-size:.72rem; padding:.28rem .55rem; border-radius:99px; background:rgba(125,211,252,.16); color:#bae6fd}
          .ss-proof-action {margin-left:auto; background:#f97316; color:#fff; border-radius:7px; padding:.38rem .62rem; font-size:.74rem; font-weight:800}
          .ss-proof-page small {color:#7dd3fc; font-weight:800}.ss-proof-page h3 {color:#fff; margin:.38rem 0 .5rem}
          .ss-proof-page p {margin:0; color:#dbeafe; font-size:.9rem; line-height:1.55}
          .ss-proof-lines {margin:.85rem 0}.ss-proof-lines i {display:block; height:7px; margin:.42rem 0; border-radius:9px; background:linear-gradient(90deg,rgba(255,255,255,.22),rgba(255,255,255,.05))}
          .ss-proof-lines i:nth-child(2) {width:91%}.ss-proof-lines i:nth-child(3) {width:77%}.ss-proof-lines i:nth-child(4) {width:84%}
          .ss-proof-progress {display:flex; align-items:center; gap:.65rem; color:#bbf7d0; font-size:.78rem; font-weight:700}
          .ss-proof-progress div {height:8px; border-radius:99px; background:rgba(255,255,255,.18); flex:1; overflow:hidden}.ss-proof-progress div span {display:block; width:64%; height:100%; background:linear-gradient(90deg,#2dd4bf,#60a5fa); border-radius:99px}
          .ss-credit-note {max-width:850px; margin:.7rem auto 1.3rem; padding:1rem 1.15rem; border-radius:13px;
            text-align:center; background:#eaf4fc; color:#174a73; border:1px solid #bfdbf0; font-weight:650}
          .ss-trust {max-width:920px; margin:1.15rem auto 1.5rem; text-align:center; padding:1rem;
            border-radius:13px; background:#fff; color:#174a73; border:1px solid #d9e5f0; font-weight:700}
          .ss-benefits {max-width:1160px; margin:1.3rem auto 2.05rem; padding:.45rem .25rem; background:rgba(255,255,255,.92); border:1px solid #d3e4f2; border-radius:17px; display:grid; grid-template-columns:repeat(3,1fr); box-shadow:0 8px 18px rgba(20,77,120,.07)}
          .ss-benefit {min-height:92px; padding:.9rem 1rem; color:#486581; font-size:.92rem; line-height:1.4; border-right:1px solid #d9e5f0; text-align:center}
          .ss-benefit:last-child {border-right:0}.ss-benefit b {display:block; color:#102a43; font-size:1rem; margin-bottom:.3rem}
          .ss-ai-grid {max-width:1040px; margin:.75rem auto 1.15rem; display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px}
          .ss-ai-card {background:linear-gradient(145deg,#fff,#f4f9fd); border:1px solid #c8ddeb; border-radius:16px; padding:1rem; text-align:center; box-shadow:0 8px 18px rgba(20,77,120,.06)}
          .ss-ai-card h3 {margin:0 0 .5rem; color:#102a43; font-size:1.22rem}.ss-ai-card p {margin:.45rem 0; color:#486581; line-height:1.43}
          .ss-ai-card .ss-ai-cost {padding:.62rem; border-radius:10px; background:#eaf4fc; color:#1269ae; font-weight:800; font-size:.86rem}.ss-ai-note {max-width:890px; margin:-.35rem auto 1rem; color:#486581; font-size:.84rem; text-align:center}
          .ss-compact-steps {max-width:960px; margin:.75rem auto 1.2rem; display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px}
          .ss-compact-step {display:flex; align-items:center; gap:.7rem; text-align:left; padding:.8rem .9rem; border:1px solid #c8ddeb; border-radius:14px; background:rgba(255,255,255,.9); color:#486581; font-size:.86rem; line-height:1.35}
          .ss-compact-step b {display:block; color:#102a43; font-size:.95rem}.ss-compact-number {flex:0 0 1.8rem; height:1.8rem; border-radius:50%; display:grid; place-items:center; background:#1689e8; color:#fff; font-weight:900}
          .ss-home-detail-caption {max-width:850px; margin:.1rem auto .7rem; text-align:center; color:#486581; font-size:.88rem}
          .ss-anchor-target {height:.1rem; scroll-margin-top:4.5rem}
          .ss-advantages-intro {max-width:850px; margin:.25rem auto .8rem; text-align:center; color:#b9d4e8; line-height:1.48}
          .ss-advantages {display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:10px; margin:.6rem 0 .35rem}
          .ss-advantage {min-height:176px; display:flex; flex-direction:column; align-items:center; text-align:center; gap:.45rem; padding:1rem .78rem; border:1px solid rgba(125,211,252,.28); border-radius:15px; background:linear-gradient(150deg,rgba(10,54,84,.94),rgba(7,31,54,.94)); color:#b9d4e8; line-height:1.4; box-shadow:0 9px 20px rgba(0,0,0,.18)}
          .ss-advantage > span {font-size:1.45rem; line-height:1.2}.ss-advantage b {display:block; color:#f4faff; margin-bottom:.18rem; font-size:.93rem}.ss-advantage p {margin:0; font-size:.82rem}
          .ss-trust-strip {max-width:1120px; margin:2.05rem auto .15rem; padding:.85rem 1rem; display:flex; align-items:center; justify-content:center; flex-wrap:wrap; gap:.55rem .95rem; border:1px solid rgba(94,234,212,.34); border-radius:15px; background:linear-gradient(135deg,rgba(8,73,80,.8),rgba(8,44,71,.9)); box-shadow:0 11px 24px rgba(0,0,0,.18)}
          .ss-trust-item {display:inline-flex; align-items:center; gap:.34rem; color:#d9fff4; font-size:.87rem; font-weight:760}.ss-trust-item::before {content:'✓'; display:grid; place-items:center; width:1.2rem; height:1.2rem; border-radius:50%; color:#073d43; background:#7ce7cf; font-size:.75rem; font-weight:950}
          [data-testid="stExpander"] .ss-section {margin:1.1rem auto .3rem}
          [data-testid="stExpander"] .ss-priority-grid {margin:.65rem 0 1rem}
          @media (max-width:1120px) {.ss-advantages{grid-template-columns:repeat(3,minmax(0,1fr))}.ss-advantage{min-height:154px}}
          @media (max-width:960px) {.ss-priority-grid{grid-template-columns:1fr 1fr}.ss-priority{min-height:0}.ss-advantages{grid-template-columns:repeat(2,minmax(0,1fr))}}
          @media (max-width:760px) {section.main > div.block-container {padding:0 1rem 2.8rem !important}.ss-hero-copy {padding:1.65rem .4rem}.ss-title {font-size:4rem}.ss-section {margin-top:2rem}.ss-proof-grid {grid-template-columns:1fr}.ss-proof-action {margin-left:0}.ss-benefits {grid-template-columns:1fr;margin:1.1rem auto 1.85rem}.ss-benefit {border-right:0;border-bottom:1px solid #d9e5f0;padding:1rem}.ss-benefit:last-child {border-bottom:0}.ss-creator {min-height:120px}.ss-language-wrap {margin:0}.ss-priority-grid,.ss-ai-grid,.ss-compact-steps,.ss-advantages{grid-template-columns:1fr}.ss-advantage{min-height:0;padding:1rem}.ss-trust-strip{align-items:stretch;display:grid;grid-template-columns:1fr;margin:1.65rem auto .15rem}.ss-trust-item{font-size:.9rem}[data-testid="stHorizontalBlock"]:has(.ss-hero-copy){flex-direction:column-reverse !important;gap:.35rem !important}[data-testid="stHorizontalBlock"]:has(.ss-hero-copy) > div{width:100% !important;flex:1 1 100% !important}.ss-editor-badge{margin:.15rem 0 .65rem}[data-testid="stMain"] .stButton,[data-testid="stMain"] .stButton button,[data-testid="stMain"] .stDownloadButton,[data-testid="stMain"] .stDownloadButton button{width:100% !important}.ss-quick-nav {position:static; border-radius:14px} [data-testid="stHorizontalBlock"]:has(.st-key-landing_signup) {flex-direction:column !important;gap:.65rem !important} [data-testid="stHorizontalBlock"]:has(.st-key-landing_signup) > div {width:100% !important;flex:1 1 100% !important}}
          [data-testid="stMain"] .stButton button {min-height:3.35rem; border-radius:11px; font-size:1.08rem;
            font-weight:800; border:1px solid #1689e8; background:#1689e8 !important;
            border-color:#1689e8 !important; color:#fff !important; box-shadow:0 6px 14px rgba(22,137,232,.18)}
          [data-testid="stMain"] .stButton button[kind="secondary"] {background:#fff !important; color:#1269ae !important; border-color:#8ec5ee !important; box-shadow:none}
          .st-key-landing_signup .stButton button {min-height:3.75rem !important;font-size:1.14rem !important;border-radius:14px !important;box-shadow:0 10px 22px rgba(22,137,232,.26) !important}
          /* Download guide: azzurro distinto dai pulsanti di accesso, con
             contrasto alto e la stessa resa sia su desktop sia su mobile. */
          .st-key-download_private_area_guide_it .stDownloadButton button,
          .st-key-download_private_area_guide_en .stDownloadButton button {
            min-height:3.45rem !important; border-radius:12px !important;
            background:linear-gradient(135deg,#1696dc,#53c7f5) !important;
            border:1px solid #0b80c1 !important; color:#fff !important;
            box-shadow:0 8px 18px rgba(22,150,220,.24) !important;
            font-weight:850 !important;
          }
          .st-key-download_private_area_guide_it .stDownloadButton button:hover,
          .st-key-download_private_area_guide_en .stDownloadButton button:hover {
            background:linear-gradient(135deg,#087fbe,#2caee0) !important;
            border-color:#056a9e !important; transform:translateY(-1px) !important;
          }
          /* Home pubblica: nasconde i comandi tecnici di Streamlit. */
          [data-testid="stHeader"] {background:transparent !important}
          [data-testid="stToolbar"], [data-testid="stToolbarActions"], [data-testid="stStatusWidget"],
          .stAppDeployButton, #MainMenu, footer, button[title="Manage app"], a[title="Manage app"],
          button[aria-label="Manage app"], a[aria-label="Manage app"] {display:none !important}
          [data-testid="stExpander"] {max-width:860px; margin:.5rem auto; background:#fff !important;
            border:1px solid #d9e5f0 !important; border-radius:12px !important; overflow:hidden}
          /* Tema della home: riprende il blu notte dell'anteprima con contrasto
             alto per testi, schede e controlli, senza influire sull'area privata. */
          .ss-hero-copy {color:#e7f2ff !important}.ss-kicker {color:#7dd3fc !important}
          .ss-version {background:rgba(12,46,76,.82) !important;border-color:rgba(125,211,252,.38) !important;color:#ccecff !important}
          .ss-title {color:#61d4ff !important;text-shadow:0 2px 16px rgba(56,189,248,.3) !important}
          .ss-headline,.ss-section h2 {color:#f8fbff !important}.ss-subtitle,.ss-muted,.ss-home-detail-caption {color:#b7d3eb !important}
          .ss-bonus {background:rgba(7,70,80,.84) !important;border-color:rgba(45,212,191,.55) !important;color:#d5fff5 !important}
          .ss-quick-nav {background:rgba(5,22,39,.82) !important;border-color:rgba(125,211,252,.3) !important;box-shadow:0 9px 21px rgba(0,0,0,.27) !important}
          .ss-quick-nav a {color:#d9efff !important}.ss-quick-nav a:hover {background:rgba(14,116,185,.35) !important;color:#fff !important}
          .ss-languages-hero {background:linear-gradient(135deg,#063153,#0872a8 56%,#1599d1 100%) !important;border-color:#35b9ef !important}
          .ss-card,.ss-priority,.ss-ai-card,.ss-feature-group,.ss-compact-step,.ss-step,.ss-trust {background:linear-gradient(145deg,rgba(10,42,70,.95),rgba(8,27,48,.96)) !important;border-color:rgba(125,211,252,.27) !important;box-shadow:0 9px 20px rgba(0,0,0,.22) !important;color:#c9deef !important}
          .ss-card h3,.ss-priority b,.ss-feature-group h3,.ss-feature strong,.ss-compact-step b,.ss-benefit b,.ss-ai-card h3 {color:#f4faff !important}
          .ss-card p,.ss-priority p,.ss-feature-group p,.ss-feature p,.ss-ai-card p,.ss-benefit {color:#b9d4e8 !important}
          .ss-priority-tag,.ss-ai-card .ss-ai-cost {background:rgba(16,121,181,.25) !important;color:#9ce4ff !important;border:1px solid rgba(125,211,252,.2)}
          .ss-benefits {background:rgba(6,27,47,.88) !important;border-color:rgba(125,211,252,.27) !important;box-shadow:0 10px 22px rgba(0,0,0,.22) !important}
          .ss-benefit {border-color:rgba(125,211,252,.2) !important}.ss-package-engine {border-color:rgba(125,211,252,.2) !important;color:#b9dff4 !important}
          .ss-price {color:#7dd3fc !important}.ss-credit-note {background:rgba(8,63,94,.78) !important;border-color:rgba(56,189,248,.35) !important;color:#d5efff !important}
          [data-testid="stSelectbox"] label {color:#cdeaff !important}[data-testid="stSelectbox"] [data-baseweb="select"] > div {background:#0a2945 !important;border-color:#2a6e9c !important;color:#eaf6ff !important}
          [data-testid="stExpander"] {background:rgba(6,27,47,.92) !important;border-color:rgba(125,211,252,.27) !important}
          [data-testid="stExpander"] details, [data-testid="stExpander"] summary,
          [data-testid="stExpander"] [data-testid="stExpanderDetails"] {background:transparent !important;color:#e5f3ff !important}
          [data-testid="stExpander"] summary:hover {background:rgba(14,116,185,.18) !important}
          [data-testid="stExpander"] [data-testid="stMarkdownContainer"] {color:#c9deef !important}
          /* Un solo percorso visibile e azioni principali subito disponibili. */
          [data-testid="stMainBlockContainer"] {padding-top:1.5rem !important}
          .ss-quick-nav {max-width:1250px; margin:.25rem auto 1rem; padding:.38rem .55rem;
            gap:.12rem; box-shadow:none !important}
          .ss-quick-nav a {padding:.4rem .52rem; white-space:nowrap}
          .ss-quick-nav .ss-store-link {border:1px solid rgba(125,211,252,.35)}
          .ss-mobile-nav {display:none}
          .ss-hero-copy {padding:1.15rem .65rem .6rem .3rem}
          .ss-hero-copy-tail {padding-top:0}
          .ss-headline {max-width:650px; font-size:clamp(2.2rem,3.1vw,3rem);
            line-height:1.08; letter-spacing:-.045em}
          .ss-subtitle {max-width:590px; font-size:1.06rem; line-height:1.52}
          .ss-bonus {margin:1.05rem 0 .45rem; font-size:.9rem}
          .ss-section {margin-top:2.2rem}
          .ss-home-path .ss-priority-grid {margin:1rem 0 1.4rem}
          .ss-home-path .ss-priority {min-height:0;
            padding:2.8rem 1.15rem 1.2rem; text-align:left; box-shadow:none !important}
          .ss-home-path .ss-priority::after {display:none}
          .ss-home-path .ss-priority b {font-size:1.08rem}
          .ss-home-path .ss-priority p {font-size:.9rem; line-height:1.48}
          @media (max-width:760px) {
            .ss-quick-nav {display:none !important}
            .ss-mobile-nav {display:block; margin:.2rem 0 .85rem;
              border:1px solid rgba(125,211,252,.35); border-radius:13px;
              background:#0b2942; color:#e7f4ff}
            .ss-mobile-nav summary {cursor:pointer; padding:.72rem .95rem;
              font-weight:800; list-style-position:inside}
            .ss-mobile-nav nav {display:grid; grid-template-columns:1fr; gap:.2rem;
              padding:.25rem .65rem .7rem; border-top:1px solid rgba(125,211,252,.22)}
            .ss-mobile-nav a {padding:.45rem .55rem; border-radius:8px;
              color:#e7f4ff !important; text-decoration:none !important}
            .ss-mobile-nav a:hover {background:#17466b}
            [data-testid="stHorizontalBlock"]:has(.ss-hero-copy) {flex-direction:column !important}
            .ss-hero-copy {padding:.55rem .25rem .35rem}
            .ss-headline {font-size:clamp(2rem,8.2vw,2.8rem); line-height:1.1}
            .ss-home-path .ss-priority {padding:2.5rem 1rem 1rem}
          }
          .ss-quick-nav a:focus-visible,.ss-mobile-nav summary:focus-visible,
          .ss-mobile-nav a:focus-visible {outline:3px solid #91d9ff; outline-offset:2px}
        </style>
        """,
        unsafe_allow_html=True,
    )
    editorial_css = Path(__file__).resolve().parent / "assets" / "home_editorial.css"
    if editorial_css.is_file():
        st.markdown(f"<style>{editorial_css.read_text(encoding='utf-8')}</style>", unsafe_allow_html=True)
    # Effetti al passaggio del mouse e animazioni leggere, solo sulla home.
    interactions_css = Path(__file__).resolve().parent / "assets" / "home_interactions.css"
    if interactions_css.is_file():
        st.markdown(f"<style>{interactions_css.read_text(encoding='utf-8')}</style>", unsafe_allow_html=True)
    # Interazioni che seguono il mouse (schede inclinabili, luce, pulsanti
    # magnetici, menu che segue lo scorrimento). Se lo script non parte, la
    # home resta identica ma solo con gli effetti CSS.
    interactions_js = Path(__file__).resolve().parent / "assets" / "home_interactions.js"
    if interactions_js.is_file():
        components.html(f"<script>{interactions_js.read_text(encoding='utf-8')}</script>", height=0)

    language_spacer, language_picker = st.columns([0.82, 0.18])
    with language_picker:
        home_language = st.selectbox(
            "🌐",
            list(HOME_COPY.keys()),
            key="commercial_home_language",
            label_visibility="collapsed",
        )
    H = HOME_COPY[home_language]
    C = HOME_BODY_COPY[home_language]
    A = HOME_AI_ENGINES_COPY[home_language]
    P = HOME_PERSONALIZATION_COPY[home_language]
    K = HOME_COMPACT_COPY[home_language]
    Q = HOME_NICHE_FEATURE[home_language]
    J = HOME_IDEA_TO_BOOK_COPY[home_language]
    V = HOME_ADVANTAGES_COPY[home_language]
    S = HOME_SECTION_TITLES[home_language]
    advantage_cards = HOME_ADVANTAGE_CARDS[home_language]
    trust_items = HOME_TRUST_STRIP[home_language]
    N = HOME_NAVIGATION[home_language]
    store_label = HOME_STORE_LABELS[home_language]
    menu_label = HOME_MENU_LABELS[home_language]
    lingua_titolo, lingua_testo = HOME_LANGUAGE_HIGHLIGHT[home_language]
    direzione_home = "rtl" if home_language == "العربية" else "ltr"

    nav_links_html = (
        f"<a href='#ss-percorso'>{N[0]}</a><a href='#ss-funzioni'>{N[1]}</a>"
        f"<a href='#ss-vantaggi'>{N[2]}</a><a href='#ss-cervelli'>{N[3]}</a>"
        f"<a href='#ss-crediti'>{N[4]}</a><a href='#ss-faq'>{N[5]}</a>"
        f"<a href='#ss-guide'>{N[6]}</a>"
        f"<a class='ss-instagram-link' href='https://www.instagram.com/scrittore.site/' target='_blank' rel='noopener noreferrer' aria-label='Instagram Scrittore Site'><svg viewBox='0 0 24 24' aria-hidden='true' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><rect x='3' y='3' width='18' height='18' rx='5'></rect><circle cx='12' cy='12' r='4'></circle><circle cx='17.5' cy='6.5' r='.7' fill='currentColor' stroke='none'></circle></svg>{N[7]}</a>"
        f"<a href='https://selfpublishingitalia.site/' target='_blank' rel='noopener noreferrer'>👥 {C['community']}</a>"
        f"<a class='ss-store-link' href='https://liberamente.site/' target='_blank' rel='noopener noreferrer'>↗ {store_label}</a>"
    )
    st.markdown(
        "<div class='ss-avanzamento' aria-hidden='true'></div>"
        f"<nav class='ss-quick-nav' aria-label='Navigazione home' dir='{direzione_home}'>{nav_links_html}</nav>"
        f"<details class='ss-mobile-nav' dir='{direzione_home}'><summary>{menu_label}</summary>"
        f"<nav aria-label='{menu_label}'>{nav_links_html}</nav></details>",
        unsafe_allow_html=True,
    )
    base_dir = Path(__file__).resolve().parent
    # Logo già ridotto (480 px): il server non ridimensiona l'originale a ogni visita.
    public_logo = base_dir / "assets" / "scrittore-site-logo-480.png"
    if not public_logo.is_file():
        public_logo = base_dir / "assets" / "scrittore-site-logo.png"
    # La home resta intenzionalmente testuale: l'idea e il percorso editoriale
    # hanno più valore di una fotografia decorativa e risultano più chiari anche
    # su telefono.
    hero_copy = st.container()
    with hero_copy:
        if public_logo.is_file():
            st.image(str(public_logo), width=180)
        else:
            st.markdown("<p class='ss-title'>Scrittore Site</p>", unsafe_allow_html=True)
        # Libro interattivo: si apre al passaggio del mouse (o al tocco) e scrive
        # la prima pagina. Solo HTML e CSS (assets/home_interactions.css).
        B = HOME_INTERACTIVE_BOOK[home_language]
        indice_libro = "".join(f"<li>{voce}</li>" for voce in B["items"])
        righe_libro = "".join(f"<span class='ss-riga'>{riga}</span>" for riga in B["lines"])
        st.markdown(
            f"<section class='ss-libro-sezione ss-libro-in-alto' dir='{direzione_home}'>"
            f"<div class='ss-libro' tabindex='0' role='img' aria-label='{B['cover']} · {B['chapter']}: {B['chapter_title']}'>"
            "<div class='ss-libro-interno'>"
            f"<div class='ss-pagina ss-pagina-dx'><small>{B['chapter']}</small><b>{B['chapter_title']}</b>"
            f"<div class='ss-righe'>{righe_libro}</div></div>"
            "<div class='ss-copertina'>"
            f"<div class='ss-copertina-fronte'><span class='ss-copertina-stella'>✦</span><b>{B['cover']}</b><i>{B['cover_sub']}</i></div>"
            f"<div class='ss-copertina-retro ss-pagina-sx'><small>{B['index']}</small><ol>{indice_libro}</ol></div></div>"
            "</div></div>"
            f"<p class='ss-libro-suggerimento'>{B['hint']}</p></section>",
            unsafe_allow_html=True,
        )

        st.markdown(
            f"""<div class='ss-hero-copy ss-hero-copy-tail'>
              <h1 class='ss-headline'>{HOME_EDITORIAL_HEADLINES[home_language]}</h1>
              <p class='ss-subtitle'>{J['subtitle']}</p>
            </div>""",
            unsafe_allow_html=True,
        )
        cta_a, cta_b = st.columns([1.45, 0.85])
        with cta_a:
            if st.button(H['start'], type="primary", use_container_width=True, key="landing_signup"):
                st.session_state["commercial_show_auth"] = True
                st.session_state["commercial_auth_hint"] = "signup"
                st.rerun()
        with cta_b:
            if st.button(H['login'], use_container_width=True, key="landing_login"):
                st.session_state["commercial_show_auth"] = True
                st.session_state["commercial_auth_hint"] = "login"
                st.rerun()
        st.markdown(f"<div class='ss-bonus'>{H['bonus']}</div>", unsafe_allow_html=True)
    st.markdown(
        f"<div class='ss-languages-hero' dir='{direzione_home}'><b>{lingua_titolo}</b><span>{lingua_testo}</span></div>",
        unsafe_allow_html=True,
    )

    # Home essenziale: mostra subito il percorso; le spiegazioni complete sono
    # raccolte in tendine, senza eliminare alcuna funzione del software.
    cards_html = "".join(
        f"<div class='ss-priority'><span class='ss-priority-ordinal'>{number}</span>"
        f"<b>{title}</b><p>{text}</p></div>"
        for number, title, text in J["cards"]
    )
    # Slide animate: cambiano da sole (si fermano col mouse sopra), con frecce,
    # pallini e scorrimento col dito. La logica è in home_interactions.js;
    # senza script resta visibile la prima slide.
    D = HOME_SLIDES[home_language]
    slide_html = "".join(
        f"<article class='ss-slide{' attiva' if n == 0 else ''}' aria-hidden='{'false' if n == 0 else 'true'}'>"
        f"<div class='ss-slide-testo'><span class='ss-slide-num'>{n + 1}</span><h3>{titolo}</h3><p>{testo}</p></div>"
        f"{HOME_SLIDE_SCENE[n]}</article>"
        for n, (titolo, testo) in enumerate(D["slide"])
    )
    punti_html = "".join(
        f"<button type='button' class='ss-punto{' attivo' if n == 0 else ''}' data-vai='{n}' aria-label='{D['vai']} {n + 1}'><span></span></button>"
        for n in range(len(D["slide"]))
    )
    slide_box = (
        f"<div class='ss-slides' tabindex='0' role='region' aria-roledescription='carousel' aria-label='{D['etichetta']}'>"
        f"<div class='ss-slides-pista'>{slide_html}</div>"
        f"<button type='button' class='ss-freccia ss-freccia-prec' data-passo='-1' aria-label='{D['prec']}'>‹</button>"
        f"<button type='button' class='ss-freccia ss-freccia-succ' data-passo='1' aria-label='{D['succ']}'>›</button>"
        f"<div class='ss-punti'>{punti_html}</div></div>"
    )
    st.markdown(
        f"<section id='ss-percorso' class='ss-home-path' dir='{direzione_home}'>"
        f"<div class='ss-section'><h2>{S['how']}</h2><p class='ss-muted'>{J['core'][1]}</p></div>"
        f"{slide_box}"
        f"<div class='ss-priority-grid'>{cards_html}</div></section>",
        unsafe_allow_html=True,
    )
    advantages_html = "".join(
        f"<div class='ss-advantage'><span>{icon}</span><div><b>{title}</b><p>{text}</p></div></div>"
        for icon, title, text in advantage_cards
    )
    st.markdown(
        f"<div id='ss-funzioni' class='ss-section' dir='{direzione_home}'><h2>{S['what']}</h2>"
        f"<p class='ss-home-detail-caption'>{K['details']}</p></div>",
        unsafe_allow_html=True,
    )
    st.markdown(
        f"<div class='ss-feature-group' dir='{direzione_home}'><h3>{Q[0]}</h3><p>{Q[1]}</p></div>",
        unsafe_allow_html=True,
    )
    with st.expander(f"⌄ {K['details']}", expanded=False):
        st.markdown(f"<div dir='{direzione_home}'>{HOME_RICH_COPY[home_language]}</div>", unsafe_allow_html=True)
    st.markdown("<div id='ss-vantaggi' class='ss-anchor-target'></div>", unsafe_allow_html=True)
    st.markdown(
        f"<div class='ss-section' dir='{direzione_home}'><h2>{S['why']}</h2>"
        f"<p class='ss-muted'>{V[1]}</p></div>",
        unsafe_allow_html=True,
    )
    with st.expander(f"✦ {V[0]}", expanded=False):
        st.markdown(
            f"<div class='ss-advantages' dir='{direzione_home}'>{advantages_html}</div>",
            unsafe_allow_html=True,
        )
    st.markdown(
        f"""<div id='ss-cervelli' class='ss-section' dir='{direzione_home}'><h2>{A[0]}</h2><p class='ss-muted'>{A[1]}</p></div>
        <div class='ss-ai-grid' dir='{direzione_home}'>
          <div class='ss-ai-card'><h3>🧠 {A[2]}</h3><p>{A[3]}</p><p class='ss-ai-cost'>{A[4]}</p></div>
          <div class='ss-ai-card'><h3>⚡ {A[5]}</h3><p>{A[6]}</p><p class='ss-ai-cost'>{A[7]}</p></div>
        </div><p class='ss-ai-note' dir='{direzione_home}'>{A[8]}</p>""",
        unsafe_allow_html=True,
    )
    with st.expander(f"✦ {K['optional']}", expanded=False):
        st.markdown(
            f"""<div dir='{direzione_home}'><div class='ss-feature-group'><h3>✍️ {P[1]}</h3><p>{P[2]}</p></div>
            <div class='ss-feature-group'><h3>⏸ {P[3]}</h3><p>{P[4]}</p></div></div>""",
            unsafe_allow_html=True,
        )
    st.markdown(
        f"<div id='ss-crediti' class='ss-section'><h2>{S['credits']}</h2><p class='ss-muted'>{C['package_sub']}</p></div>",
        unsafe_allow_html=True,
    )
    price_columns = st.columns(len(PACKAGES))
    nomi_pacchetti = HOME_PACKAGE_NAMES[home_language]
    stima_etichetta, stima_prova, nota_stima = HOME_ENGINE_ESTIMATE_COPY[home_language]
    for posizione, (column, (package_key, package)) in enumerate(zip(price_columns, PACKAGES.items())):
        price = f"€ {package['amount_cents'] / 100:.2f}".replace(".", ",")
        stima_gpt, stima_deepseek = PACKAGE_ENGINE_BOOKS[package_key]
        etichetta_gpt = "libro standard" if home_language == "Italiano" and stima_gpt == 1 else stima_etichetta
        etichetta_deepseek = "libro standard" if home_language == "Italiano" and stima_deepseek == 1 else stima_etichetta
        stima_cervelli = (
            stima_prova if not stima_gpt else
            f"🧠 Cervello costoso: {stima_gpt} {etichetta_gpt} · 85 {C['credit_word']} / {stima_etichetta.rstrip('s')}<br>"
            f"⚡ Cervello economico: {stima_deepseek} {etichetta_deepseek} · 28⅓ {C['credit_word']} / {stima_etichetta.rstrip('s')}"
        )
        with column:
            st.markdown(
                f"<div class='ss-card ss-package-card'><h3>{nomi_pacchetti[posizione]}</h3>"
                f"<div class='ss-price'>{price}</div><p>{package['credits']} {C['credit_word']}</p>"
                f"<p>{C['package_hints'][posizione]}</p><span class='ss-package-engine'><strong>{stima_cervelli}</strong></span></div>",
                unsafe_allow_html=True,
            )

    st.markdown(
        f"<p class='ss-muted' dir='{direzione_home}'>"
        f"{nota_stima}</p>",
        unsafe_allow_html=True,
    )

    faq_title, faq_subtitle, faq_items = HOME_FAQ_COPY[home_language]
    faq_items = [*faq_items, *HOME_FAQ_EXTRA[home_language]]
    trust_html = "".join(
        f"<span class='ss-trust-item'>{item}</span>" for item in trust_items
    )
    st.markdown(
        f"<div class='ss-trust-strip' dir='{direzione_home}'>{trust_html}</div>"
        f"<div id='ss-faq' class='ss-section' dir='{direzione_home}'><h2>{S['faq']}</h2>"
        f"<p class='ss-muted'>{faq_subtitle}</p></div>",
        unsafe_allow_html=True,
    )
    for posizione, (domanda, risposta) in enumerate(faq_items):
        with st.expander(domanda, expanded=False):
            st.write(risposta)

    guide_title, guide_text, italian_guide_label, english_guide_label = HOME_GUIDES_COPY[home_language]
    # Le guide sono file statici (static/, server.enableStaticServing): un link
    # normale le scarica solo al clic. Prima st.download_button le inviava al
    # browser (1,7 MB) a ogni apertura della home.
    st.markdown(
        f"<div id='ss-guide' class='ss-section' dir='{direzione_home}'><h2>{guide_title}</h2>"
        f"<p class='ss-muted'>{guide_text}</p></div>",
        unsafe_allow_html=True,
    )
    italian_column, english_column = st.columns(2, gap="medium")
    guide_da_mostrare = (
        (italian_column, "italian", italian_guide_label, f"Guida-area-riservata-Scrittore-Site-Italiano-v{COMMERCIAL_VERSION}.pdf",
         "La guida in italiano sarà disponibile a breve."),
        (english_column, "english", english_guide_label, f"Scrittore-Site-Private-Area-Guide-English-v{COMMERCIAL_VERSION}.pdf",
         "The English guide will be available soon."),
    )
    for colonna, lingua_guida, etichetta, nome_file, testo_mancante in guide_da_mostrare:
        with colonna:
            link = _public_guide_link(HOME_GUIDE_FILES[lingua_guida])
            if link:
                st.markdown(
                    f"<a class='ss-guida-pdf ss-guida-pdf-{lingua_guida}' href='{link}' download='{nome_file}' "
                    f"target='_blank' rel='noopener'>{etichetta}</a>",
                    unsafe_allow_html=True,
                )
            else:
                st.info(testo_mancante)
    return

    st.markdown("<div class='ss-section'><h2>Da un’idea a un libro: un esempio concreto</h2><p class='ss-muted'>La stessa idea passa dalla sidebar all’indice, poi diventa un manoscritto controllabile e modificabile.</p></div>", unsafe_allow_html=True)
    st.markdown(
        """<div class='ss-proof'>
          <div class='ss-proof-top'><span class='ss-dot'></span><span class='ss-dot'></span><span class='ss-dot'></span>
          <b>Demo di un progetto editoriale</b><span class='ss-proof-label'>ESEMPIO</span></div>
          <div class='ss-proof-grid'>
            <div class='ss-proof-index'><b>1. SIDEBAR COMPILATA</b>
              <span><strong>Titolo:</strong> Yoga per il benessere</span>
              <span><strong>Genere:</strong> Meditazione / Mindfulness</span>
              <span><strong>Obiettivo:</strong> creare una pratica quotidiana</span>
              <span class='active'>Lunghezza: Standard KDP</span>
              <span><strong>2. INDICE:</strong> capitoli e sottocapitoli ordinati</span>
            </div>
            <div class='ss-proof-page'>
              <div class='ss-proof-toolbar'><span class='ss-proof-pill'>Anteprima</span><span class='ss-proof-pill'>Capitolo 2</span><span class='ss-proof-action'>Testo in lettura</span></div>
              <small>3. MANOSCRITTO GENERATO E MODIFICABILE</small><h3>Creare una routine che dura</h3>
              <p>Il testo nasce dall’indice e dal brief. Puoi correggerlo, rigenerare soltanto una parte, ascoltarlo e verificare la coerenza prima dell’esportazione.</p>
              <div class='ss-proof-lines'><i></i><i></i><i></i><i></i></div>
              <div class='ss-proof-progress'><span>Sezioni completate</span><div><span></span></div><span>64%</span></div>
            </div>
          </div>
        </div>""",
        unsafe_allow_html=True,
    )

    st.markdown(
        """<div class='ss-section'><h2>Il tuo studio editoriale, in un unico spazio</h2>
        <p class='ss-muted'>Dall'idea alla bozza esportabile: ogni fase è guidata, modificabile e sotto il tuo controllo.</p></div>
        <div class='ss-priority-grid'>
          <div class='ss-priority'><div class='ss-priority-icon'>✍️</div><b>Scrivi il libro completo</b>
          <p>Genera in sequenza ogni capitolo e sottocapitolo dell'indice, oppure lavora su una singola sezione quando preferisci.</p><span class='ss-priority-tag'>IL CUORE DEL SOFTWARE</span></div>
          <div class='ss-priority'><div class='ss-priority-icon'>🧠</div><b>Indice studiato e verificato</b>
          <p>Ricerca preliminare delle fonti, indice professionale, voto editoriale e rigenerazione guidata dai miglioramenti suggeriti.</p><span class='ss-priority-tag'>STRUTTURA PIÙ SOLIDA</span></div>
          <div class='ss-priority'><div class='ss-priority-icon'>🔍</div><b>Qualità sotto controllo</b>
          <p>Controlli su coerenza, completezza, ripetizioni, finali tronchi e dati aggiornabili prima dell'esportazione.</p><span class='ss-priority-tag'>REVISIONE GUIDATA</span></div>
          <div class='ss-priority'><div class='ss-priority-icon'>💾</div><b>Il lavoro resta tuo</b>
          <p>Salva la sessione nel tuo account oppure scarica un archivio CSV completo: sidebar, indice, testi, fonti e immagini restano recuperabili.</p><span class='ss-priority-tag'>ARCHIVIO PORTABILE</span></div>
        </div>""",
        unsafe_allow_html=True,
    )

    st.markdown(f"<div class='ss-section'><h2>{H['create']}</h2><p class='ss-muted'>{H['create_sub']}</p></div>", unsafe_allow_html=True)
    creator_cards = st.columns(3)
    for column, icon_class, icon, title, text in (
        (creator_cards[0], "", "⚙", H['c1'], H['c1t']),
        (creator_cards[1], "recipe", "♨", H['c2'], H['c2t']),
        (creator_cards[2], "story", "✦", H['c3'], H['c3t']),
    ):
        with column:
            st.markdown(f"<div class='ss-creator'><div class='ss-creator-icon {icon_class}'>{icon}</div><div class='ss-creator-copy'><b>{title}</b><p>{text}</p></div><div class='ss-creator-arrow'>→</div></div>", unsafe_allow_html=True)

    st.markdown("<div class='ss-section'><h2>Per chi è Scrittore Site</h2><p class='ss-muted'>Non serve esperienza tecnica: scegli il punto da cui vuoi partire.</p></div>", unsafe_allow_html=True)
    pubblico_a, pubblico_b, pubblico_c = st.columns(3)
    for colonna, titolo, testo in (
        (pubblico_a, "🌱 Autori esordienti", "Hai un'idea ma non sai come trasformarla in una struttura ordinata? La sidebar e l'indice guidato ti accompagnano passo dopo passo."),
        (pubblico_b, "🛠️ Professionisti e formatori", "Trasforma competenze, procedure e materiali di lavoro in manuali pratici, guide, saggi e percorsi didattici."),
        (pubblico_c, "🎓 Docenti e creator di Test Prep", "Crea quiz, simulazioni, soluzioni commentate e materiali per preparazione esami mantenendo il controllo sul contenuto."),
    ):
        with colonna:
            st.markdown(f"<div class='ss-step'><strong>{titolo}</strong>{testo}</div>", unsafe_allow_html=True)

    st.markdown("<div class='ss-section'><h2>Come funziona Scrittore Site</h2><p class='ss-muted'>Segui il percorso e mantieni il controllo su ogni scelta del tuo libro.</p></div>", unsafe_allow_html=True)
    s1, s2, s3 = st.columns(3)
    for column, title, text in (
        (s1, "1. Definisci il progetto", "Inserisci titolo, lingua, pubblico, genere, obiettivo e argomento. Puoi aggiungere istruzioni e approfondimenti importanti."),
        (s2, "2. Crea e migliora", "Genera l’indice, valuta la struttura e sviluppa le singole parti o l’intero libro. Puoi fermarti, controllare e rigenerare ciò che desideri."),
        (s3, "3. Controlla, salva ed esporta", "Usa anteprima, lettore vocale e controllo di coerenza. Salva la sessione, crea una copia CSV completa oppure esporta il manoscritto in Word o PDF."),
    ):
        with column:
            st.markdown(f"<div class='ss-step'><strong>{title}</strong>{text}</div>", unsafe_allow_html=True)

    st.markdown("<div class='ss-section'><h2>Esempi di progetti che puoi realizzare</h2><p class='ss-muted'>Sono esempi di utilizzo: il titolo, il tono e i contenuti restano sempre scelti da te.</p></div>", unsafe_allow_html=True)
    esempi = st.columns(4)
    for colonna, icona, titolo, testo in (
        (esempi[0], "🧘", "Guida al benessere", "Un percorso pratico su yoga, mindfulness o abitudini quotidiane, con esercizi e limiti chiari."),
        (esempi[1], "🧪", "Manuale tecnico", "Procedure, controlli, esempi e avvertenze per software, processi professionali o competenze operative."),
        (esempi[2], "📚", "Test Prep", "Preparazione strutturata con teoria, quiz, simulazioni svolgibili e soluzioni commentate separate."),
        (esempi[3], "✨", "Narrativa", "Romanzi e racconti con personaggi, conflitto, svolte e conclusione coerente con il genere scelto."),
    ):
        with colonna:
            st.markdown(f"<div class='ss-card'><h3>{icona} {titolo}</h3><p>{testo}</p></div>", unsafe_allow_html=True)

    st.markdown("<div class='ss-section'><h2>Tutte le funzioni, senza complessità</h2><p class='ss-muted'>Strumenti concreti per progettare, scrivere, correggere, ascoltare e preparare il tuo manoscritto.</p></div>", unsafe_allow_html=True)
    gruppo_progetto, gruppo_scrittura, gruppo_controllo = st.columns(3)
    with gruppo_progetto:
        st.markdown("""<div class='ss-feature-group'><h3>🧭 Progetta</h3>
        <p><strong>Brief editoriale completo</strong><br>Titolo, autore, genere, stile, punto di vista, obiettivo e approfondimenti.</p>
        <p><strong>9 lingue disponibili</strong><br>Interfaccia e progetto adattati alla lingua scelta.</p>
        <p><strong>Fonti esterne</strong><br>Carica PDF o Word: il software crea un dossier interno per indice e stesura.</p>
        <p><strong>Indice professionale</strong><br>Ricerca, generazione, voto e rigenerazione guidata.</p></div>""", unsafe_allow_html=True)
    with gruppo_scrittura:
        st.markdown("""<div class='ss-feature-group'><h3>✍️ Scrivi e modifica</h3>
        <p><strong>Sezione, capitolo o libro completo</strong><br>Scegli tu quanto delegare all'AI e metti in pausa quando vuoi.</p>
        <p><strong>Rigenerazione mirata</strong><br>Migliora soltanto la parte necessaria con istruzioni personali.</p>
        <p><strong>Quiz, esempi, ricette e Test Prep</strong><br>Contenuti pratici calibrati sul genere del libro.</p>
        <p><strong>Ricerca e sostituzione globale</strong><br>Uniforma nomi, termini e formulazioni in tutte le sezioni.</p></div>""", unsafe_allow_html=True)
    with gruppo_controllo:
        st.markdown("""<div class='ss-feature-group'><h3>🔎 Controlla e pubblica</h3>
        <p><strong>Controllo del manoscritto</strong><br>Coerenza, ripetizioni, completezza, lunghezza e qualità editoriale.</p>
        <p><strong>Verifica dei fatti</strong><br>Controllo mirato dei dati aggiornabili quando serve.</p>
        <p><strong>Anteprima e lettore vocale</strong><br>Ascolta il libro con voce, velocità, pausa, avanzamento e passaggio in lettura evidenziato.</p>
        <p><strong>Word, PDF e KDP</strong><br>Esporta il manoscritto e prepara la formattazione editoriale.</p>
        <p><strong>Archivio CSV completo</strong><br>Esporta o importa sidebar, indice, sezioni, fonti e immagini per riprendere un progetto quando vuoi.</p></div>""", unsafe_allow_html=True)

    st.markdown("<div class='ss-section'><h2>Importa / Esporta: il progetto è sempre nelle tue mani</h2><p class='ss-muted'>Oltre ai file Word e PDF, puoi creare una copia completa e portabile del lavoro editoriale.</p></div>", unsafe_allow_html=True)
    archivio_a, archivio_b, archivio_c = st.columns(3)
    for colonna, titolo, testo in (
        (archivio_a, "📥 Esporta progetto completo in CSV", "Con un solo download salvi sidebar, lingua, titolo, obiettivo, indice, capitoli, sottocapitoli, fonti e immagini associate. È una fotografia del lavoro aperto in quel momento."),
        (archivio_b, "📤 Importa e riprendi", "Carica un CSV precedentemente esportato da Scrittore Site: il software ricostruisce nella pagina tutti i campi della sidebar, l’indice e le sezioni scritte. Puoi controllare il risultato prima di fare altro."),
        (archivio_c, "💾 Decidi tu quando salvare", "Dopo un’importazione, il progetto resta nella sessione finché non scegli “SALVA SESSIONE”. Solo allora viene aggiornato il tuo archivio personale; “RIAPRI L’ULTIMO SALVATAGGIO” resta sempre una scelta volontaria."),
    ):
        with colonna:
            st.markdown(f"<div class='ss-step'><strong>{titolo}</strong>{testo}</div>", unsafe_allow_html=True)
    st.markdown("<div class='ss-trust'>CSV serve a salvare e ripristinare il progetto editoriale completo. Word e PDF servono invece a leggere, revisionare, stampare o pubblicare il manoscritto.</div>", unsafe_allow_html=True)

    st.markdown("<div class='ss-section'><h2>Crediti chiari, controllo totale</h2></div>", unsafe_allow_html=True)
    st.markdown("<div class='ss-credit-note'>Un libro standard usa 75 crediti per la stesura delle sezioni e 10 per l'indice: 85 crediti con il cervello costoso. Con il cervello economico lo stesso calcolo equivale a 85 unità interne, cioè 28⅓ crediti. Le funzioni opzionali vengono sempre mostrate con un preventivo separato.</div>", unsafe_allow_html=True)
    st.markdown("<div class='ss-trust'>Il libro resta sotto il tuo controllo: puoi fermare la scrittura, rivedere ogni sezione e decidere tu cosa esportare o pubblicare.</div>", unsafe_allow_html=True)
    invito_a, invito_b = st.columns([1.35, 0.65])
    with invito_a:
        if st.button("✒️ Inizia Gratis con 50 crediti", type="primary", use_container_width=True, key="landing_signup_mid"):
            st.session_state["commercial_show_auth"] = True
            st.session_state["commercial_auth_hint"] = "signup"
            st.rerun()
    with invito_b:
        if st.button("Accedi", use_container_width=True, key="landing_login_mid"):
            st.session_state["commercial_show_auth"] = True
            st.session_state["commercial_auth_hint"] = "login"
            st.rerun()

    st.markdown("<div class='ss-section'><h2>Pacchetti crediti chiari</h2><p class='ss-muted'>Stima basata su libri standard completi: 75 crediti di sezioni + 10 di indice. Cervello costoso richiede 85 crediti per libro; Cervello economico 28⅓ crediti. Le attività opzionali restano escluse dal conteggio.</p></div>", unsafe_allow_html=True)
    price_columns = st.columns(len(PACKAGES))
    for column, (package_key, package) in zip(price_columns, PACKAGES.items()):
        price = f"€ {package['amount_cents'] / 100:.2f}".replace(".", ",")
        guida = PACKAGE_HOME_GUIDE.get(package_key, {})
        with column:
            st.markdown(
                f"<div class='ss-card'><h3>{package['name'].replace('Pacchetto ', '')}</h3>"
                f"<div class='ss-price'>{price}</div><p>{package['credits']} crediti</p>"
                f"<p><strong>{guida.get('ideal', '')}</strong></p>"
                f"<p>{guida.get('estimate', PACKAGE_BOOK_ESTIMATES[package_key])}</p></div>",
                unsafe_allow_html=True,
            )
    st.caption(PACKAGE_ESTIMATE_NOTE)

    st.markdown("<div class='ss-section'><h2>Domande frequenti</h2><p class='ss-muted'>Le informazioni essenziali prima di iniziare.</p></div>", unsafe_allow_html=True)
    with st.expander("Come funzionano i crediti?"):
        st.write("I crediti servono solo per le elaborazioni IA: indice, scrittura, rigenerazioni, controlli e strumenti avanzati. Prima di ogni azione a consumo vedi il preventivo. Se terminano, il lavoro già creato resta leggibile, modificabile ed esportabile.")
    with st.expander("I miei dati e il mio libro sono privati?"):
        st.write("Ogni account mantiene separati crediti e progetto. Il manoscritto non viene pubblicato automaticamente e resta sempre sotto il tuo controllo. Per maggiore sicurezza, usa una password personale e conserva una copia CSV del progetto importante.")
    with st.expander("Come salvo e recupero una stesura?"):
        st.write("Durante il lavoro i dati restano nella pagina. Premi “SALVA SESSIONE” per conservarli nel tuo account. Dopo un nuovo accesso l’editor parte pulito: se vuoi riaprire il progetto salvato, premi “RIAPRI L’ULTIMO SALVATAGGIO”.")
    with st.expander("A cosa serve il CSV del progetto?"):
        st.write("Il CSV è una copia portabile completa: sidebar, indice, sezioni, fonti e immagini associate. Puoi esportarlo come backup e reimportarlo in Scrittore Site. Dopo l’importazione controlli il progetto e decidi tu se premere “SALVA SESSIONE” per aggiornarlo anche nel tuo account.")
    with st.expander("Qual è la differenza tra CSV, Word e PDF?"):
        st.write("CSV serve per salvare e ripristinare il progetto modificabile. Word serve per continuare la revisione editoriale. PDF serve per leggere, condividere, stampare o preparare una bozza per la pubblicazione.")
    with st.expander("Posso modificare o pubblicare il libro quando voglio?"):
        st.write("Sì. Indice e sezioni restano modificabili; puoi rigenerare soltanto le parti necessarie. Nessuna pubblicazione avviene in automatico: la decisione finale è sempre tua.")
    with st.expander("Come posso ricevere assistenza?"):
        st.write("Nella sidebar trovi il pulsante CONTATTI, che apre WhatsApp con un messaggio già predisposto. Puoi anche entrare nella Community per confrontarti con altri utenti.")



def _account_gate() -> dict[str, Any]:
    if _mode() == "demo":
        return _init_demo_account()

    if not _supabase_ready():
        st.error("Configurazione account non disponibile. Riprova più tardi.")
        st.stop()

    if _render_password_recovery():
        st.stop()

    if st.session_state.pop("commercial_password_updated_notice", False):
        st.success("Password aggiornata correttamente. Ora puoi accedere con quella nuova.")

    current = st.session_state.get("commercial_user")
    if current:
        return current

    _stile_pagina_accesso()
    st.title("Accedi a Scrittore Site")
    st.caption("Ogni account mantiene separati crediti e sessione di lavoro.")
    if st.button("← Torna alla home", key="commercial_back_to_home"):
        st.session_state.pop("commercial_show_auth", None)
        st.session_state.pop("commercial_auth_hint", None)
        st.rerun()
    # Da "Inizia gratis" si apre direttamente la scheda di registrazione.
    scheda_iniziale = "Crea account" if st.session_state.get("commercial_auth_hint") == "signup" else None
    access_tab, signup_tab = st.tabs(["Accedi", "Crea account"], default=scheda_iniziale)
    with access_tab:
        email = st.text_input("Email", key="commercial_login_email")
        password = st.text_input("Password", type="password", key="commercial_login_password")
        if st.button("Accedi", type="primary", key="commercial_login"):
            try:
                utente = _supabase_login(email, password)
                _apri_progetto_pulito_dopo_accesso()
                st.session_state["commercial_user"] = utente
                _scrivi_cookie_sessione(utente.get("refresh_token", ""))
                # Il rerun successivo consegna al componente il solo comando
                # "save", senza un secondo richiamo nella stessa pagina.
                st.rerun()
            except Exception as error:
                st.error(str(error))
        with st.expander("Password dimenticata?"):
            st.caption("Inserisci la tua e-mail: riceverai un link sicuro per impostare una nuova password.")
            recovery_email = st.text_input("E-mail per il recupero", key="commercial_recovery_email")
            if st.button("Invia il link di recupero", key="commercial_recovery_button"):
                if not recovery_email.strip():
                    st.warning("Inserisci prima il tuo indirizzo e-mail.")
                else:
                    try:
                        _supabase_recover_password(recovery_email)
                        st.success("Se l'indirizzo è registrato, riceverai a breve il link di recupero.")
                    except Exception as error:
                        st.error(str(error))
    with signup_tab:
        email = st.text_input("Email", key="commercial_signup_email")
        password = st.text_input("Password", type="password", key="commercial_signup_password")
        if st.button("Crea account", key="commercial_signup"):
            try:
                nuovo_account = _supabase_signup(email, password)
                codice_invito = _normalizza_codice_referral(
                    st.session_state.get("commercial_pending_referral_code", "")
                )
                esito_referral = _collega_referral_nuovo_account(nuovo_account.get("id", ""))
                referral_in_attesa = bool(_normalizza_codice_referral(
                    st.session_state.get("commercial_pending_referral_code", "")
                ))
                st.session_state["commercial_pending_confirmation_email"] = email.strip()
                # Supabase risponde "ok" anche per un'email già registrata, ma in quel
                # caso non restituisce un ID nuovo: l'avviso parte solo per i nuovi utenti.
                if nuovo_account.get("id") and not nuovo_account.get("esistente"):
                    _avvisa_admin_nuovo_utente(
                        nuovo_account.get("email") or email.strip(),
                        codice_invito,
                    )
                st.success("Account creato. Controlla l'email di conferma, poi accedi.")
                if esito_referral.get("status") == "claimed":
                    st.info(
                        "Invito registrato: il bonus sarà assegnato automaticamente "
                        "dopo il tuo primo acquisto di un pacchetto ammesso."
                    )
                elif referral_in_attesa:
                    st.warning(
                        "Account creato, ma l’invito non è stato ancora registrato. "
                        "Non effettuare acquisti: aggiorna la pagina o contatta l’assistenza."
                    )
            except Exception as error:
                st.error(str(error))
        st.divider()
        st.caption("Non hai ricevuto l’email di conferma?")
        resend_email = st.text_input(
            "Email per reinviare la conferma",
            value=st.session_state.get("commercial_pending_confirmation_email", ""),
            key="commercial_resend_confirmation_email",
        )
        if st.button("Reinvia email di conferma", key="commercial_resend_confirmation"):
            if not resend_email.strip():
                st.warning("Inserisci prima il tuo indirizzo e-mail.")
            else:
                try:
                    _supabase_resend_confirmation(resend_email)
                    st.success("Se esiste una registrazione da confermare, riceverai a breve una nuova email.")
                except Exception as error:
                    st.error(str(error))
    st.stop()


def _balance(user_id: str) -> int:
    if _is_admin():
        # Valore tecnico di compatibilità: la UI visualizza ∞ e gli addebiti sono ignorati.
        return 1_000_000_000
    if _mode() == "demo" or not _supabase_ready():
        return int(st.session_state.get("commercial_demo_credits", DEMO_INITIAL_CREDITS))
    profile = _supabase("GET", "rest/v1/writer_profiles", params={"select": "credits", "id": f"eq.{user_id}", "limit": "1"})
    if not profile:
        raise RuntimeError("Profilo crediti non trovato. Esegui prima lo script commercial_setup.sql.")
    return int(profile[0]["credits"])


def _demo_ledger(reason: str, delta: int, reference: str) -> None:
    ledger = st.session_state.setdefault("commercial_demo_ledger", [])
    ledger.append({"when": __import__("datetime").datetime.now().isoformat(timespec="seconds"), "reason": reason, "delta": delta, "reference": reference})


def _impronta_monitoraggio(valore: str) -> str:
    """Restituisce un identificativo tecnico non reversibile per i report."""
    return hashlib.sha256(str(valore or "").encode("utf-8", "ignore")).hexdigest()[:20]


def _contesto_progetto_monitoraggio(user: dict[str, Any]) -> dict[str, str]:
    """Prepara identificativi tecnici senza salvare titolo, prompt o manoscritto."""
    sessione = str(st.session_state.get("id_sessione_utente", "") or "")
    titolo = str(st.session_state.get("book_title", "") or "").strip()
    autore = str(st.session_state.get("book_author", "") or "").strip()
    utente = str(user.get("id", "") or "")
    progetto = "|".join((utente, titolo.casefold(), autore.casefold()))
    return {
        "session_fingerprint": _impronta_monitoraggio(sessione) if sessione else "",
        "project_fingerprint": _impronta_monitoraggio(progetto) if titolo or autore else "",
    }


def _salva_contesto_addebito(
    reference: str,
    reason: str,
    amount: int,
    user: dict[str, Any],
    *,
    billing_status: str,
    deepseek_units_estimated: int = 0,
) -> None:
    """Collega un addebito alla sua cartellina economica interna.

    Il riferimento continua a essere quello già usato dal ledger. Il nuovo
    macro_operation_id raggruppa invece tutte le chiamate API successive della
    stessa azione senza introdurre un secondo addebito.
    """
    contesti = st.session_state.setdefault("commercial_ai_operation_contexts", {})
    dati_progetto = _contesto_progetto_monitoraggio(user)
    contesti[reference] = {
        "macro_operation_id": uuid.uuid4().hex,
        "operation_requested": str(reason or "ai_request")[:120],
        "user_category": "admin" if _is_admin(user) else "customer",
        "billing_status": billing_status,
        "credits_requested": max(0, int(amount or 0)),
        "deepseek_units_estimated": max(0, int(deepseek_units_estimated or 0)),
        "session_fingerprint": dati_progetto["session_fingerprint"],
        "project_fingerprint": dati_progetto["project_fingerprint"],
    }
    # Lo stato serve solo alla sessione attiva per completare il log: una
    # protezione piccola evita crescita inutile durante elaborazioni molto lunghe.
    if len(contesti) > 600:
        for chiave in list(contesti)[:100]:
            contesti.pop(chiave, None)


def _contesto_addebito(reference: str | None) -> dict[str, Any]:
    contesti = st.session_state.get("commercial_ai_operation_contexts", {}) or {}
    valore = contesti.get(str(reference or ""), {})
    return valore if isinstance(valore, dict) else {}


def _segna_rimborso_monitoraggio(reference: str) -> None:
    contesto = _contesto_addebito(reference)
    if contesto:
        contesto["billing_status"] = "refunded"
    if _mode() == "demo" or not _supabase_ready():
        return
    try:
        _supabase(
            "PATCH",
            "rest/v1/writer_ai_usage_events",
            payload={
                "billing_status": "refunded",
                "credits_charged": 0,
                "deepseek_units": 0,
                "charged_value_eur": 0,
                "success": False,
                "error_code": "refunded",
            },
            params={"reference": f"eq.{reference}:billing"},
        )
    except Exception:
        # Il rimborso del saldo resta la fonte primaria: una telemetria non
        # disponibile non deve mai impedire il rimborso né la prosecuzione UI.
        return


def _registra_ancora_economica(reference: str) -> None:
    """Registra l'unico addebito della cartellina, separandolo dalle API.

    L'ancora ha token e costo API pari a zero; le sue chiamate figlie
    conserveranno invece solo token e costi. In questo modo il pannello può
    sommare l'intera cartellina senza addebitare due volte il lettore.
    """
    user = st.session_state.get("commercial_user_context") or {}
    if not user or _mode() == "demo" or not _supabase_ready():
        return
    contesto = _contesto_addebito(reference)
    if not contesto:
        return
    try:
        dettaglio = dettaglio_addebito_ai(reference, int(contesto.get("credits_requested", 0) or 0))
        provider = "DeepSeek V4 Pro" if usa_deepseek() and contesto.get("operation_requested") not in CHAT_SOLO_GPT_OPERAZIONI else "GPT-5.4 (OpenAI)"
        valore_eur = (
            dettaglio["deepseek_units"] * 0.02
            if provider.casefold().startswith("deepseek")
            else dettaglio["credits_charged"] * 0.06
        )
        payload = {
            "user_id": str(user.get("id", "") or ""),
            "reference": f"{reference}:billing",
            "provider": provider,
            "model": "billing-anchor",
            "operation": str(contesto.get("operation_requested", "ai_request"))[:120],
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "reasoning_tokens": 0,
            "credits_requested": int(contesto.get("credits_requested", 0) or 0),
            "credits_charged": int(dettaglio["credits_charged"]),
            "deepseek_units": int(dettaglio["deepseek_units"]),
            "estimated_cost_usd": 0,
            "web_search_calls": 0,
            "pricing_band": "billing",
            "pricing_version": PREZZI_API_VERSIONE,
            "success": True,
            "error_code": "",
            "macro_operation_id": str(contesto.get("macro_operation_id", reference)),
            "parent_reference": "",
            "user_category": str(dettaglio["user_category"]),
            "billing_status": str(dettaglio["billing_status"]),
            "event_kind": "billing_anchor",
            "session_fingerprint": str(contesto.get("session_fingerprint", "")),
            "project_fingerprint": str(contesto.get("project_fingerprint", "")),
            "deepseek_units_estimated": int(contesto.get("deepseek_units_estimated", 0) or 0),
            "charged_value_eur": round(max(0.0, valore_eur), 6),
            "input_cost_usd": 0,
            "cached_input_cost_usd": 0,
            "output_cost_usd": 0,
            "web_cost_usd": 0,
            "cost_currency": "USD",
            "duration_ms": 0,
            "retry_of": "",
        }
        try:
            _supabase("POST", "rest/v1/writer_ai_usage_events", payload=payload)
        except Exception:
            compatibile = dict(payload)
            for campo in (
                "web_search_calls", "pricing_band", "pricing_version", "macro_operation_id",
                "parent_reference", "user_category", "billing_status", "event_kind",
                "session_fingerprint", "project_fingerprint", "deepseek_units_estimated",
                "charged_value_eur", "input_cost_usd", "cached_input_cost_usd",
                "output_cost_usd", "web_cost_usd", "cost_currency", "duration_ms", "retry_of",
            ):
                compatibile.pop(campo, None)
            _supabase("POST", "rest/v1/writer_ai_usage_events", payload=compatibile)
        contesto["billing_anchor_registered"] = True
    except Exception:
        return


def charge_credits(reason: str = "ai_request", amount: int = AI_REQUEST_CREDITS) -> str:
    """Addebita prima dell'IA e apre la cartellina economica dell'azione.

    Il comportamento del saldo non cambia: l'unica aggiunta è il contesto
    tecnico che permetterà di associare le sotto-chiamate allo stesso lavoro.
    """
    user = st.session_state["commercial_user_context"]
    reference = uuid.uuid4().hex
    if _is_admin(user):
        _salva_contesto_addebito(reference, reason, amount, user, billing_status="admin_exempt")
        _registra_ancora_economica(reference)
        return reference
    if usa_deepseek() and reason not in CHAT_SOLO_GPT_OPERAZIONI:
        unita = _unita_deepseek(reason, amount)
        if _mode() == "demo" or not _supabase_ready():
            residue = int(st.session_state.get("commercial_demo_deepseek_units", 0))
            totale = residue + unita
            addebito = totale // DEEPSEEK_UNITI_PER_CREDITO
            balance = _balance(user["id"])
            if balance < addebito:
                st.session_state["commercial_credit_limit"] = True
                raise CommercialCreditError("Crediti insufficienti. Ricarica il saldo prima di avviare un'altra elaborazione.")
            st.session_state["commercial_demo_deepseek_units"] = totale % DEEPSEEK_UNITI_PER_CREDITO
            st.session_state["commercial_demo_credits"] = balance - addebito
            st.session_state.setdefault("commercial_deepseek_charges", {})[reference] = {
                "units": unita, "charged": addebito,
            }
            if addebito:
                _demo_ledger(reason, -addebito, reference)
            _salva_contesto_addebito(
                reference, reason, amount, user,
                billing_status="deepseek_units_consumed",
                deepseek_units_estimated=unita,
            )
            _registra_ancora_economica(reference)
            return reference

        result = _supabase(
            "POST", "rest/v1/rpc/spend_deepseek_units",
            payload={"p_user_id": user["id"], "p_units": unita, "p_reason": reason, "p_reference": reference},
        )
        if not isinstance(result, dict) or not result.get("ok"):
            st.session_state["commercial_credit_limit"] = True
            raise CommercialCreditError("Crediti insufficienti. Ricarica il saldo prima di avviare un'altra elaborazione.")
        st.session_state.setdefault("commercial_deepseek_charges", {})[reference] = {
            "units": unita, "charged": int(result.get("charged", 0)),
        }
        _salva_contesto_addebito(
            reference, reason, amount, user,
            billing_status="deepseek_units_consumed",
            deepseek_units_estimated=unita,
        )
        _registra_ancora_economica(reference)
        return reference

    if _mode() == "demo" or not _supabase_ready():
        balance = _balance(user["id"])
        if balance < amount:
            st.session_state["commercial_credit_limit"] = True
            raise CommercialCreditError("Crediti insufficienti. Ricarica il saldo prima di avviare un'altra elaborazione.")
        st.session_state["commercial_demo_credits"] = balance - amount
        _demo_ledger(reason, -amount, reference)
        _salva_contesto_addebito(reference, reason, amount, user, billing_status="charged")
        _registra_ancora_economica(reference)
        return reference

    result = _supabase("POST", "rest/v1/rpc/spend_credits", payload={"p_user_id": user["id"], "p_credits": amount, "p_reason": reason, "p_reference": reference})
    if result is not True:
        st.session_state["commercial_credit_limit"] = True
        raise CommercialCreditError("Crediti insufficienti. Ricarica il saldo prima di avviare un'altra elaborazione.")
    _salva_contesto_addebito(reference, reason, amount, user, billing_status="charged")
    _registra_ancora_economica(reference)
    return reference


def refund_credits(reference: str, reason: str = "ai_request_failed", amount: int = AI_REQUEST_CREDITS) -> None:
    user = st.session_state.get("commercial_user_context")
    if not user:
        return
    if _is_admin(user):
        _segna_rimborso_monitoraggio(reference)
        return
    movimento_deepseek = (st.session_state.get("commercial_deepseek_charges", {}) or {}).pop(reference, None)
    if movimento_deepseek:
        unita = int(movimento_deepseek.get("units", 0))
        addebito = int(movimento_deepseek.get("charged", 0))
        if _mode() == "demo" or not _supabase_ready():
            residue = int(st.session_state.get("commercial_demo_deepseek_units", 0))
            st.session_state["commercial_demo_deepseek_units"] = (residue - unita) % DEEPSEEK_UNITI_PER_CREDITO
            if addebito:
                st.session_state["commercial_demo_credits"] = _balance(user["id"]) + addebito
                _demo_ledger(reason, addebito, reference)
            _segna_rimborso_monitoraggio(reference)
            return
        _supabase(
            "POST", "rest/v1/rpc/refund_deepseek_units",
            payload={
                "p_user_id": user["id"], "p_units": unita, "p_charged": addebito,
                "p_reason": reason, "p_reference": reference,
            },
        )
        _segna_rimborso_monitoraggio(reference)
        return
    if _mode() == "demo" or not _supabase_ready():
        st.session_state["commercial_demo_credits"] = _balance(user["id"]) + amount
        _demo_ledger(reason, amount, reference)
        _segna_rimborso_monitoraggio(reference)
        return
    _supabase("POST", "rest/v1/rpc/refund_credits", payload={"p_user_id": user["id"], "p_credits": amount, "p_reason": reason, "p_reference": reference})
    _segna_rimborso_monitoraggio(reference)


def _numero_utilizzo(usage: Any, *nomi: str) -> int:
    """Legge in modo tollerante i token restituiti dai due provider.

    I provider usano talvolta oggetti SDK e talvolta dizionari; questo
    adattatore mantiene il registro disponibile anche quando manca un campo
    opzionale come i token di cache o di ragionamento.
    """
    for nome in nomi:
        valore = usage.get(nome) if isinstance(usage, dict) else getattr(usage, nome, None)
        if valore is not None:
            try:
                return max(0, int(valore))
            except (TypeError, ValueError):
                continue
    return 0


def _dettaglio_utilizzo(usage: Any) -> dict[str, int]:
    dettagli_input = usage.get("prompt_tokens_details", {}) if isinstance(usage, dict) else getattr(usage, "prompt_tokens_details", None)
    dettagli_output = usage.get("completion_tokens_details", {}) if isinstance(usage, dict) else getattr(usage, "completion_tokens_details", None)
    dettagli_input = dettagli_input or {}
    dettagli_output = dettagli_output or {}
    return {
        "input_tokens": _numero_utilizzo(usage, "prompt_tokens", "input_tokens"),
        "output_tokens": _numero_utilizzo(usage, "completion_tokens", "output_tokens"),
        "cached_input_tokens": _numero_utilizzo(dettagli_input, "cached_tokens", "cache_read_input_tokens", "prompt_cache_hit_tokens"),
        "reasoning_tokens": _numero_utilizzo(dettagli_output, "reasoning_tokens"),
        "audio_seconds": _numero_utilizzo(usage, "audio_seconds", "seconds"),
    }


PREZZI_API_VERSIONE = "2026-09-07"
DEEPSEEK_V41_FLASH_ATTIVA_DA = dt.datetime(2026, 9, 10, 4, tzinfo=dt.timezone.utc)


def _fascia_deepseek(orario: dt.datetime | None = None) -> tuple[str, tuple[float, float, float], str]:
    """Restituisce la tariffa DeepSeek applicabile all'istante UTC indicato.

    Lo storico fino al 10 settembre 2026, ore 04:00 UTC, resta valorizzato
    con V4 Pro. Da quell'istante DeepSeek instrada Pro su V4.1 Flash: il
    registro applica i prezzi Flash senza alterare righe precedenti.

    I valori sono input cache miss, cache hit e output per un milione di token.
    """
    istante = orario or dt.datetime.now(dt.timezone.utc)
    if istante.tzinfo is None:
        istante = istante.replace(tzinfo=dt.timezone.utc)
    utc = istante.astimezone(dt.timezone.utc)
    ora_punta = utc.weekday() < 5 and (1 <= utc.hour < 4 or 6 <= utc.hour < 10)
    if utc >= DEEPSEEK_V41_FLASH_ATTIVA_DA:
        if ora_punta:
            return "DeepSeek Flash · punta UTC", (0.30, 0.006, 1.20), "deepseek-v4.1-flash-2026-09-10"
        return "DeepSeek Flash · ridotta UTC", (0.15, 0.003, 0.60), "deepseek-v4.1-flash-2026-09-10"
    if ora_punta:
        return "DeepSeek V4 Pro · punta UTC", (1.32, 0.044, 3.96), "deepseek-v4-pro-2026-09-07"
    return "DeepSeek V4 Pro · ridotta UTC", (0.66, 0.022, 1.98), "deepseek-v4-pro-2026-09-07"


def conteggio_ricerche_web(risposta: Any) -> int:
    """Conta in modo prudente le chiamate web effettivamente restituite dal provider."""
    def valore(oggetto: Any, nome: str, predefinito=None):
        return oggetto.get(nome, predefinito) if isinstance(oggetto, dict) else getattr(oggetto, nome, predefinito)

    elementi = list(valore(risposta, "output", []) or [])
    for scelta in list(valore(risposta, "choices", []) or []):
        messaggio = valore(scelta, "message", None)
        elementi.extend(list(valore(messaggio, "tool_calls", []) or []))
    totale = 0
    for elemento in elementi:
        tipo = f"{valore(elemento, 'type', '')} {valore(elemento, 'name', '')}".casefold()
        if "web_search" in tipo or "web search" in tipo:
            totale += 1
    return totale


def _dettaglio_costo_api_calcolato_usd(
    provider: str,
    model: str,
    token: dict[str, int],
    *,
    web_search_calls: int = 0,
    orario: dt.datetime | None = None,
) -> dict[str, Any]:
    """Calcola e separa le componenti del costo API, senza toccare i crediti."""
    modello = str(model or "").casefold()
    if modello == "gpt-transcribe":
        # Tariffa audio per minuto; la registrazione è gratuita in crediti utente.
        costo_audio = round(max(0, int(token.get("audio_seconds", 0))) * 0.0045 / 60, 8)
        return {
            "total_usd": costo_audio,
            "input_usd": costo_audio,
            "cached_input_usd": 0.0,
            "output_usd": 0.0,
            "web_usd": 0.0,
            "pricing_band": "GPT transcription · audio",
            "pricing_version": "openai-gpt-transcribe-2026-10-24",
        }
    input_tokens = max(0, int(token.get("input_tokens", 0)))
    output_tokens = max(0, int(token.get("output_tokens", 0)))
    cached = min(input_tokens, max(0, int(token.get("cached_input_tokens", 0))))
    if str(provider).casefold().startswith("deepseek") or "deepseek" in modello:
        fascia, (prezzo_input, prezzo_cache, prezzo_output), versione = _fascia_deepseek(orario)
    elif "mini" in modello:
        prezzo_input, prezzo_cache, prezzo_output = 0.75, 0.075, 4.50
        fascia, versione = "GPT-5.4 mini", f"openai-gpt-5.4-mini-{PREZZI_API_VERSIONE}"
    else:
        prezzo_input, prezzo_cache, prezzo_output = 2.50, 0.25, 15.00
        fascia, versione = "GPT-5.4", f"openai-gpt-5.4-{PREZZI_API_VERSIONE}"
        # Oltre 272.000 token di input GPT-5.4 passa al listino long-context
        # ufficiale per l'intera richiesta: input/cache ×2 e output ×1,5.
        if input_tokens > 272_000:
            prezzo_input, prezzo_cache, prezzo_output = 5.00, 0.50, 22.50
            fascia = "GPT-5.4 · long context"
    costo_input = (input_tokens - cached) * prezzo_input / 1_000_000
    costo_cache = cached * prezzo_cache / 1_000_000
    costo_output = output_tokens * prezzo_output / 1_000_000
    # OpenAI addebita $0,01 per ricerca web; i token dei risultati sono già
    # inclusi nell'uso restituito dalla risposta e vengono quindi conteggiati sopra.
    costo_ricerche = 0.01 * max(0, int(web_search_calls or 0)) if "openai" in versione else 0.0
    costo_totale = round(max(0.0, costo_input + costo_cache + costo_output + costo_ricerche), 8)
    return {
        "total_usd": costo_totale,
        "input_usd": round(max(0.0, costo_input), 8),
        "cached_input_usd": round(max(0.0, costo_cache), 8),
        "output_usd": round(max(0.0, costo_output), 8),
        "web_usd": round(max(0.0, costo_ricerche), 8),
        "pricing_band": fascia,
        "pricing_version": versione,
    }


def _costo_api_calcolato_usd(
    provider: str,
    model: str,
    token: dict[str, int],
    *,
    web_search_calls: int = 0,
    orario: dt.datetime | None = None,
) -> tuple[float, str, str]:
    """Compatibilità per i punti del software che richiedono il totale storico."""
    dettaglio = _dettaglio_costo_api_calcolato_usd(
        provider, model, token, web_search_calls=web_search_calls, orario=orario
    )
    return dettaglio["total_usd"], dettaglio["pricing_band"], dettaglio["pricing_version"]


def dettaglio_addebito_ai(reference: str, amount: int) -> dict[str, Any]:
    """Restituisce l'addebito effettivo e distingue amministratore, DS e rimborso."""
    user = st.session_state.get("commercial_user_context") or {}
    contesto = _contesto_addebito(reference)
    if _is_admin(user):
        return {
            "credits_charged": 0,
            "deepseek_units": 0,
            "user_category": "admin",
            "billing_status": "admin_exempt",
        }
    movimenti = st.session_state.get("commercial_deepseek_charges", {}) or {}
    movimento = movimenti.get(reference)
    # Solo DeepSeek crea questo movimento. In precedenza il fallback vuoto
    # veniva trattato come un movimento valido e ogni chiamata GPT risultava
    # erroneamente a zero crediti nel pannello amministratore.
    if isinstance(movimento, dict) and movimento:
        return {
            "credits_charged": max(0, int(movimento.get("charged", 0) or 0)),
            "deepseek_units": max(0, int(movimento.get("units", 0) or 0)),
            "user_category": "customer",
            "billing_status": str(contesto.get("billing_status", "deepseek_units_consumed")),
        }
    return {
        "credits_charged": max(0, int(amount or 0)),
        "deepseek_units": 0,
        "user_category": "customer",
        "billing_status": str(contesto.get("billing_status", "charged" if amount else "internal_unbilled")),
    }


def registra_utilizzo_ai(
    *,
    reference: str | None,
    operation: str,
    model: str,
    usage: Any = None,
    credits_requested: int = 0,
    web_search_calls: int = 0,
    success: bool = True,
    refunded: bool = False,
    error_code: str = "",
    macro_operation_id: str = "",
    parent_reference: str = "",
    event_kind: str = "api_call",
    duration_ms: int = 0,
    retry_of: str = "",
) -> None:
    """Registra solo dati tecnici aggregati delle chiamate AI.

    Non memorizza prompt, risposte, titoli o contenuti del libro. Il registro
    è una telemetria amministrativa best-effort: se Supabase non è disponibile,
    una generazione editoriale non viene mai bloccata per questo motivo.
    """
    user = st.session_state.get("commercial_user_context") or {}
    user_id = str(user.get("id", "") or "")
    if not user_id or _mode() == "demo" or not _supabase_ready():
        return
    try:
        event_reference = str(reference or uuid.uuid4().hex)
        billing_reference = str(parent_reference or event_reference)
        contesto = _contesto_addebito(billing_reference)
        dettaglio = _dettaglio_utilizzo(usage)
        provider = "DeepSeek V4 Pro" if usa_deepseek() and operation not in CHAT_SOLO_GPT_OPERAZIONI else "GPT-5.4 (OpenAI)"
        costo = _dettaglio_costo_api_calcolato_usd(
            provider,
            model,
            dettaglio,
            web_search_calls=web_search_calls,
            orario=dt.datetime.now(dt.timezone.utc),
        )
        # Una sotto-chiamata eredita la cartellina, ma non può mai registrare
        # un secondo addebito: quello resta ancorato al riferimento principale.
        addebito = dettaglio_addebito_ai(
            billing_reference,
            0 if parent_reference else credits_requested,
        )
        if contesto.get("billing_anchor_registered"):
            addebito["credits_charged"] = 0
            addebito["deepseek_units"] = 0
            addebito["billing_status"] = "included_in_macro"
        if refunded or not success:
            addebito["credits_charged"] = 0
            addebito["deepseek_units"] = 0
            addebito["billing_status"] = "refunded" if refunded else "failed"
        elif parent_reference:
            addebito["credits_charged"] = 0
            addebito["deepseek_units"] = 0
            addebito["billing_status"] = "included_in_macro"
        valore_addebito_eur = (
            addebito["deepseek_units"] * 0.02
            if provider.casefold().startswith("deepseek")
            else addebito["credits_charged"] * 0.06
        )
        payload = {
            "user_id": user_id,
            "reference": event_reference,
            "provider": provider,
            "model": str(model or ""),
            "operation": str(operation or "ai_request")[:120],
            "input_tokens": dettaglio["input_tokens"],
            "output_tokens": dettaglio["output_tokens"],
            "cached_input_tokens": dettaglio["cached_input_tokens"],
            "reasoning_tokens": dettaglio["reasoning_tokens"],
            "credits_requested": max(0, int(credits_requested or 0)),
            "credits_charged": addebito["credits_charged"],
            "deepseek_units": addebito["deepseek_units"],
            "estimated_cost_usd": costo["total_usd"],
            "web_search_calls": max(0, int(web_search_calls or 0)),
            "pricing_band": costo["pricing_band"],
            "pricing_version": costo["pricing_version"],
            "success": bool(success),
            "error_code": str(error_code or "")[:160],
            "macro_operation_id": str(macro_operation_id or contesto.get("macro_operation_id", event_reference)),
            "parent_reference": str(parent_reference or ""),
            "user_category": str(addebito["user_category"]),
            "billing_status": str(addebito["billing_status"]),
            "event_kind": str(event_kind or "api_call")[:40],
            "session_fingerprint": str(contesto.get("session_fingerprint", "")),
            "project_fingerprint": str(contesto.get("project_fingerprint", "")),
            "deepseek_units_estimated": max(0, int(contesto.get("deepseek_units_estimated", 0) or 0)),
            "charged_value_eur": round(max(0.0, valore_addebito_eur), 6),
            "input_cost_usd": costo["input_usd"],
            "cached_input_cost_usd": costo["cached_input_usd"],
            "output_cost_usd": costo["output_usd"],
            "web_cost_usd": costo["web_usd"],
            "cost_currency": "USD",
            "duration_ms": max(0, int(duration_ms or 0)),
            "retry_of": str(retry_of or "")[:120],
        }
        try:
            _supabase("POST", "rest/v1/writer_ai_usage_events", payload=payload)
        except Exception:
            # Finché la migrazione non è installata conserviamo il registro
            # storico minimo, senza interrompere mai l'elaborazione editoriale.
            payload_compatibile = dict(payload)
            for campo in (
                "web_search_calls", "pricing_band", "pricing_version",
                "macro_operation_id", "parent_reference", "user_category",
                "billing_status", "event_kind", "session_fingerprint",
                "project_fingerprint", "deepseek_units_estimated", "charged_value_eur",
                "input_cost_usd", "cached_input_cost_usd", "output_cost_usd",
                "web_cost_usd", "cost_currency", "duration_ms", "retry_of",
            ):
                payload_compatibile.pop(campo, None)
            _supabase("POST", "rest/v1/writer_ai_usage_events", payload=payload_compatibile)
    except Exception:
        # Il registro non deve mai compromettere un testo, un addebito o un
        # salvataggio. L'assenza della tabella viene segnalata solo nel pannello
        # amministratore, dopo l'esecuzione della migrazione SQL.
        return


def _grant_admin_credits(target_email: str, amount: int, reason: str) -> tuple[str, int]:
    """Accredita crediti a un utente dal pannello protetto dell'amministratore."""
    email = str(target_email or "").strip().lower()
    if not email or "@" not in email:
        raise RuntimeError("Inserisci un indirizzo email valido.")
    if amount <= 0:
        raise RuntimeError("Inserisci un numero di crediti maggiore di zero.")
    if _mode() == "demo" or not _supabase_ready():
        raise RuntimeError("L'accredito manuale è disponibile solo nella modalità collegata a Supabase.")

    profili = _supabase(
        "GET",
        "rest/v1/writer_profiles",
        params={"select": "id,email,credits", "email": f"eq.{email}", "limit": "1"},
    )
    if not profili:
        raise RuntimeError("Nessun account trovato con questa email.")
    profilo = profili[0]
    riferimento = f"admin_manual_{uuid.uuid4().hex}"
    esito = _supabase(
        "POST",
        "rest/v1/rpc/refund_credits",
        payload={
            "p_user_id": profilo["id"],
            "p_credits": int(amount),
            "p_reason": f"admin_manual: {str(reason or 'accredito manuale').strip()[:120]}",
            "p_reference": riferimento,
        },
    )
    if esito is not True:
        raise RuntimeError("L'accredito non è stato completato. Riprova una sola volta.")
    nuovo_saldo = int(profilo["credits"]) + int(amount)
    return str(profilo["email"]), nuovo_saldo


def _grant_demo_credits(package: dict[str, Any]) -> None:
    st.session_state["commercial_demo_credits"] = _balance(st.session_state["commercial_user_context"]["id"]) + int(package["credits"])
    _demo_ledger("demo_topup", int(package["credits"]), uuid.uuid4().hex)


def _create_checkout(package_key: str) -> str:
    package = PACKAGES[package_key]
    user = st.session_state["commercial_user_context"]
    base_url = _secret("APP_BASE_URL").rstrip("/")
    payload = {
        "mode": "payment",
        "success_url": f"{base_url}/?checkout=success&session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{base_url}/?checkout=cancelled",
        "customer_email": user["email"],
        "metadata[user_id]": user["id"],
        "metadata[package_key]": package_key,
        "metadata[credits]": str(package["credits"]),
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": package["currency"],
        "line_items[0][price_data][unit_amount]": str(package["amount_cents"]),
        "line_items[0][price_data][product_data][name]": f"Scrittore Site — {package['name']}",
    }
    response = requests.post("https://api.stripe.com/v1/checkout/sessions", auth=(_secret("STRIPE_SECRET_KEY"), ""), data=payload, timeout=20)
    if not response.ok:
        raise RuntimeError("Impossibile creare il pagamento. Riprova o contatta l'assistenza.")
    return response.json()["url"]


def _process_checkout_return() -> None:
    """Mostra l'esito del ritorno da Stripe; il webhook accredita i crediti."""
    if _mode() == "demo" or not (
        _payments_enabled() and _stripe_ready() and _supabase_ready()
    ):
        return
    try:
        outcome = st.query_params.get("checkout", "")
        session_id = st.query_params.get("session_id", "")
    except Exception:
        return
    if outcome == "cancelled":
        st.info("Pagamento annullato: nessun credito è stato addebitato.")
        return
    if outcome != "success" or not session_id:
        return

    try:
        response = requests.get(
            f"https://api.stripe.com/v1/checkout/sessions/{session_id}",
            auth=(_secret("STRIPE_SECRET_KEY"), ""),
            timeout=20,
        )
        if not response.ok:
            raise RuntimeError("Sessione di pagamento non verificabile.")
        checkout = response.json()
        user = st.session_state["commercial_user_context"]
        metadata = checkout.get("metadata", {})
        package_key = metadata.get("package_key", "")
        package = PACKAGES.get(package_key) or LEGACY_PACKAGES.get(package_key)
        if checkout.get("payment_status") != "paid" or not package or metadata.get("user_id") != user["id"]:
            raise RuntimeError("Il pagamento non corrisponde all'account o al pacchetto selezionato.")
        granted = _supabase(
            "POST",
            "rest/v1/rpc/grant_checkout_credits",
            payload={
                "p_session_id": session_id,
                "p_user_id": user["id"],
                "p_package_key": package_key,
                "p_credits": int(package["credits"]),
            },
        )
        if granted is True:
            st.session_state["commercial_checkout_notice"] = (
                f"Pagamento verificato: aggiunti {package['credits']} crediti."
            )
        else:
            st.session_state["commercial_checkout_notice"] = (
                "Questo pagamento era già stato registrato: il saldo è aggiornato."
            )
        st.query_params.clear()
        # Riapre l'app in stato pulito dopo Stripe: il saldo nella sidebar
        # viene quindi riletto subito da Supabase, senza nuovo login.
        st.rerun()
    except Exception as error:
        st.error(f"Pagamento ricevuto ma non ancora accreditato: {error}")


def _render_referral_sidebar(user: dict[str, Any]) -> None:
    """Mostra il link referral senza esporre email, saldi o inviti di altri utenti."""
    lingua = st.session_state.get("editor_language", "Italiano")
    testo = REFERRAL_COPY.get(lingua, REFERRAL_COPY["Italiano"])
    with st.container(key="ss_blocco_invita"), st.expander(testo["title"], expanded=False):
        st.caption(testo["intro"])
        codice = _codice_referral_personale(str(user.get("id", "")))
        if not codice:
            st.info("Il tuo link personale sarà disponibile tra pochi istanti. Riprova aggiornando il saldo.")
            return

        base_url = _secret("APP_BASE_URL").rstrip("/") or "https://scrittoresite.streamlit.app"
        link = f"{base_url}/?ref={codice}"
        st.markdown(f"**{testo['link']}**")
        st.code(link, language=None)
        st.caption(testo["copy"])
        st.caption(testo["rewards"])

        riepilogo = _riepilogo_referral(str(user.get("id", "")))
        if not riepilogo["registered"]:
            st.caption(testo["empty"])
        else:
            prima, seconda, terza = st.columns(3)
            prima.metric(testo["registered"], riepilogo["registered"])
            seconda.metric(testo["rewarded"], riepilogo["rewarded"])
            terza.metric(testo["pending"], riepilogo["pending"])


def logout_sicuro_richiesto() -> bool:
    """Indica che l'utente vuole uscire solo dopo il salvataggio finale."""
    user = st.session_state.get("commercial_user_context") or {}
    return bool(
        st.session_state.get("commercial_logout_requested_for")
        and str(st.session_state.get("commercial_logout_requested_for")) == str(user.get("id", ""))
    )


def richiedi_logout_sicuro(user: dict[str, Any]) -> None:
    """Acquisisce subito la sidebar e rinvia la chiusura al salvataggio finale.

    Il bottone Esci viene disegnato prima dell'editor. Conservare qui la
    fotografia dei widget evita che un rerun successivo salvi una sidebar
    precedente, parziale o temporaneamente svuotata.
    """
    owner = str(user.get("id", "") or "")
    memoria = dict(st.session_state.get(CHIAVE_MEMORIA_SIDEBAR, {}) or {})
    widget_values = {}
    for nome, chiave in CAMPI_SALVATAGGIO_PROGETTO.items():
        valore = st.session_state.get(chiave, memoria.get(nome, ""))
        widget_values[chiave] = "" if valore is None else valore
    st.session_state["commercial_logout_sidebar_snapshot"] = {
        "owner": owner,
        "widget_values": widget_values,
    }
    st.session_state["commercial_logout_requested_for"] = owner


def annulla_logout_sicuro(messaggio: str) -> None:
    """Conserva la sessione aperta se la fotografia finale non arriva al cloud."""
    st.session_state.pop("commercial_logout_requested_for", None)
    st.session_state.pop("commercial_logout_sidebar_snapshot", None)
    st.session_state["commercial_logout_error"] = str(messaggio or "Salvataggio finale non riuscito.")


def completa_logout_sicuro() -> None:
    """Cancella la sessione soltanto dopo conferma del salvataggio finale."""
    _cancella_cookie_sessione()
    for chiave in list(st.session_state.keys()):
        if not chiave.startswith("commercial_"):
            del st.session_state[chiave]
    for chiave in (
        "commercial_logout_snapshot",
        "commercial_logout_snapshot_owner",
        "commercial_logout_sidebar_snapshot",
        "commercial_logout_requested_for",
        "commercial_logout_error",
        "commercial_user",
        "commercial_user_context",
        "commercial_show_auth",
        "commercial_project_reset_requested",
        "commercial_project_reset_completed",
    ):
        st.session_state.pop(chiave, None)
    st.rerun()


def _commerce_sidebar() -> None:
    user = st.session_state["commercial_user_context"]
    is_admin = _is_admin(user)
    # Contenitore con nome: la visita guidata inquadra tutta l'area crediti
    # (saldo, aggiorna, contatti, ricarica, movimenti). Nessun cambio di funzioni.
    with st.sidebar, st.container(key="ss_blocco_crediti"):
        st.markdown("### 💳 Crediti")
        if _mode() == "demo":
            st.caption("Modalità dimostrativa: saldo valido solo per questa sessione.")
        else:
            st.caption(f"Account: {user['email']}")

        refresh_clicked = st.button(
            "🔄 AGGIORNA SALDO CREDITI",
            key="commercial_refresh_credits",
            use_container_width=True,
            type="secondary",
            help="Usalo dopo un acquisto completato in un'altra scheda.",
        )
        if is_admin:
            st.metric("Saldo disponibile", "∞ crediti")
            st.success("Account amministratore: crediti illimitati attivi.")
        else:
            st.metric("Saldo disponibile", f"{_balance(user['id'])} crediti")
        if refresh_clicked:
            st.success("Saldo crediti aggiornato.")
        checkout_notice = st.session_state.pop("commercial_checkout_notice", "")
        if checkout_notice:
            st.success(checkout_notice)
        if not is_admin and _mode() != "demo":
            st.caption("Dopo un pagamento concluso in un'altra scheda, premi il pulsante azzurro qui sopra.")

        lingua_sidebar = st.session_state.get("editor_language", "Italiano")
        testo_contatti = CONTACT_LABELS.get(lingua_sidebar, CONTACT_LABELS["Italiano"])
        st.container(key="ss_blocco_contatti").link_button(
            f"💬 {testo_contatti}",
            "https://wa.me/393282693777?text=Scrivo%20da%20Scrittore%20Site",
            use_container_width=True,
            help="WhatsApp",
        )

        if not is_admin and _mode() != "demo":
            _render_referral_sidebar(user)

        if is_admin:
            with st.expander("🧪 Collaudo software", expanded=False):
                st.caption(
                    "Disponibile solo all'amministratore. Carica un progetto breve in un ambiente di prova: "
                    "non consuma crediti utente e non sovrascrive la bozza salvata nel tuo account. "
                    "Le chiamate AI restano reali e possono quindi consumare API."
                )
                profilo_collaudo = st.selectbox(
                    "Modalità di collaudo",
                    ["Manuale e controlli", "Test Prep e simulazioni", "Narrativa e stile"],
                    key="commercial_admin_test_profile",
                    help="Ogni modalità usa un brief breve e completo, adatto a controllare prompt e comportamento specifico del genere.",
                )
                cervello_collaudo = st.selectbox(
                    "Cervello da collaudare",
                    ["GPT-5.4 (OpenAI)", "DeepSeek V4 Pro"],
                    key="commercial_admin_test_provider",
                    format_func=nome_cervello,
                )
                if st.button(
                    "🧪 TESTA SOFTWARE CON PROGETTO BREVE",
                    type="primary",
                    use_container_width=True,
                    key="commercial_admin_launch_short_test",
                ):
                    st.session_state["commercial_admin_test_request"] = {
                        "provider": cervello_collaudo,
                        "profilo": profilo_collaudo,
                    }
                    st.rerun()
                if st.session_state.get("admin_test_mode"):
                    st.info(
                        "Collaudo attivo: usa i normali comandi per indice, stesura, controllo, anteprima, "
                        "lettore e import/export. Il pulsante di chiusura nel laboratorio ripristina la sessione precedente."
                    )
                storico_collaudi = st.session_state.get("commercial_admin_test_history", [])
                if storico_collaudi:
                    with st.expander("Storico ultimi collaudi", expanded=False):
                        st.dataframe(storico_collaudi[-10:], use_container_width=True, hide_index=True)

            with st.expander("🛡️ Amministrazione crediti", expanded=False):
                st.caption("Visibile solo agli account amministratore. Ogni accredito viene registrato nello storico dell'utente.")
                try:
                    profili_utenti = _supabase(
                        "GET",
                        "rest/v1/writer_profiles",
                        params={
                            "select": "id,email,credits,updated_at",
                            "order": "email.asc",
                            "limit": "1000",
                        },
                    ) or []
                except Exception as error:
                    profili_utenti = []
                    st.warning(f"Impossibile caricare l'elenco utenti: {error}")

                if profili_utenti:
                    st.caption(f"Utenti registrati: {len(profili_utenti)}")
                    st.dataframe(
                        [
                            {
                                "Email": profilo.get("email", ""),
                                "Crediti": int(profilo.get("credits", 0)),
                                "Ultimo aggiornamento": str(profilo.get("updated_at", ""))[:19].replace("T", " "),
                            }
                            for profilo in profili_utenti
                        ],
                        use_container_width=True,
                        hide_index=True,
                    )
                    target_email = st.selectbox(
                        "Seleziona l'utente",
                        options=[""] + [str(profilo.get("email", "")) for profilo in profili_utenti],
                        format_func=lambda email: "— Seleziona un utente —" if not email else email,
                        key="commercial_admin_credit_email",
                    )
                else:
                    target_email = st.text_input(
                        "Email dell'utente",
                        key="commercial_admin_credit_email",
                        placeholder="utente@email.com",
                    )
                amount = st.number_input(
                    "Crediti da aggiungere",
                    min_value=1,
                    max_value=100_000,
                    value=50,
                    step=1,
                    key="commercial_admin_credit_amount",
                )
                reason = st.text_input(
                    "Nota per lo storico",
                    value="accredito manuale amministratore",
                    key="commercial_admin_credit_reason",
                )
                if st.button(
                    "➕ Aggiungi crediti all'utente",
                    type="primary",
                    use_container_width=True,
                    key="commercial_admin_grant_credits",
                ):
                    try:
                        email_confermata, nuovo_saldo = _grant_admin_credits(target_email, int(amount), reason)
                        st.success(f"Accreditati {int(amount)} crediti a {email_confermata}. Nuovo saldo: {nuovo_saldo} crediti.")
                    except Exception as error:
                        st.error(str(error))

            with st.expander("📧 Email agli utenti", expanded=False):
                st.caption("Visibile solo agli account amministratore.")
                _pannello_email_utenti(profili_utenti, user)

            with st.expander("📊 Consumi AI, ricavi e margini", expanded=False):
                st.caption(
                    "Registro tecnico riservato: non contiene prompt, testi o titoli. L'email dell'account è "
                    "visibile solo qui all'amministratore, per associare ogni costo alla relativa operazione."
                )
                campi_monitoraggio_economico = (
                    "created_at,user_id,reference,provider,model,operation,input_tokens,output_tokens,cached_input_tokens,"
                    "reasoning_tokens,credits_requested,credits_charged,deepseek_units,estimated_cost_usd,"
                    "web_search_calls,pricing_band,pricing_version,success,macro_operation_id,parent_reference,"
                    "user_category,billing_status,event_kind,session_fingerprint,project_fingerprint,"
                    "deepseek_units_estimated,charged_value_eur,input_cost_usd,cached_input_cost_usd,"
                    "output_cost_usd,web_cost_usd,cost_currency,duration_ms,retry_of"
                )
                campi_monitoraggio_compatibili = (
                    "created_at,user_id,reference,provider,model,operation,input_tokens,output_tokens,cached_input_tokens,"
                    "reasoning_tokens,credits_requested,credits_charged,deepseek_units,estimated_cost_usd,"
                    "web_search_calls,pricing_band,pricing_version,success"
                )
                try:
                    utilizzi = _supabase(
                        "GET",
                        "rest/v1/writer_ai_usage_events",
                        params={"select": campi_monitoraggio_economico, "order": "created_at.desc", "limit": "2000"},
                    ) or []
                    tracciamento_economico_attivo = True
                except Exception:
                    try:
                        utilizzi = _supabase(
                            "GET",
                            "rest/v1/writer_ai_usage_events",
                            params={"select": campi_monitoraggio_compatibili, "order": "created_at.desc", "limit": "500"},
                        ) or []
                        tracciamento_economico_attivo = False
                    except Exception:
                        utilizzi = None
                        tracciamento_economico_attivo = False
                if utilizzi is None:
                    st.info(
                        "Il registro sarà attivo dopo l'esecuzione delle migrazioni "
                        "commercial_ai_usage_migration.sql e commercial_economic_tracking_migration.sql nel SQL Editor di Supabase."
                    )
                elif not utilizzi:
                    st.caption("Nessuna chiamata AI registrata dopo l'attivazione del monitoraggio.")
                else:
                    email_per_utente = {
                        str(profilo.get("id", "")): str(profilo.get("email", ""))
                        for profilo in profili_utenti
                        if profilo.get("id") and profilo.get("email")
                    }

                    def nome_utente_monitoraggio(voce):
                        """Restituisce l'email solo nel pannello amministratore corrente."""
                        utente_id = str(voce.get("user_id", "") or "")
                        if not utente_id:
                            return "Storico senza account"
                        return email_per_utente.get(utente_id, "Account non disponibile")

                    def numero(voce, campo):
                        try:
                            return float(voce.get(campo, 0) or 0)
                        except (TypeError, ValueError):
                            return 0.0

                    def valore_economico(voce):
                        valore_salvato = numero(voce, "charged_value_eur")
                        if valore_salvato:
                            return valore_salvato
                        if str(voce.get("provider", "")).casefold().startswith("deepseek"):
                            return numero(voce, "deepseek_units") * 0.02
                        return numero(voce, "credits_charged") * 0.06

                    clienti = [voce for voce in utilizzi if voce.get("user_category") == "customer"]
                    amministratore = [voce for voce in utilizzi if voce.get("user_category") == "admin"]
                    storico_non_classificato = [
                        voce for voce in utilizzi
                        if voce.get("user_category", "legacy_unknown") not in {"customer", "admin"}
                    ]
                    base_economica = clienti if tracciamento_economico_attivo else []
                    costo_clienti_usd = sum(numero(voce, "estimated_cost_usd") for voce in base_economica)
                    ricavo_clienti_eur = sum(valore_economico(voce) for voce in base_economica)
                    # Valore indicativo e dichiarato, modificabile tramite Secrets: non sostituisce il cambio contabile.
                    cambio_usd_eur = float(os.getenv("USD_TO_EUR_REPORTING_RATE", "0.8614"))
                    costo_clienti_eur = costo_clienti_usd * cambio_usd_eur
                    margine_clienti_eur = ricavo_clienti_eur - costo_clienti_eur
                    margine_percentuale = (margine_clienti_eur / ricavo_clienti_eur * 100) if ricavo_clienti_eur else 0.0
                    macro_clienti = {
                        str(voce.get("macro_operation_id", ""))
                        for voce in base_economica if str(voce.get("macro_operation_id", ""))
                    }
                    preventivi_totali = sum(int(numero(voce, "credits_requested")) for voce in utilizzi)
                    crediti_addebitati = sum(int(numero(voce, "credits_charged")) for voce in clienti)
                    unita_deepseek = sum(int(numero(voce, "deepseek_units")) for voce in clienti)
                    token_totali = sum(
                        int(numero(voce, "input_tokens")) + int(numero(voce, "output_tokens"))
                        for voce in utilizzi
                    )
                    chiamate_ok = sum(1 for voce in utilizzi if voce.get("success"))
                    riepilogo_1, riepilogo_2, riepilogo_3, riepilogo_4 = st.columns(4)
                    for colonna, etichetta, valore in (
                        (riepilogo_1, "Chiamate registrate", str(len(utilizzi))),
                        (riepilogo_2, "Azioni utente tracciate", str(len(macro_clienti)) if tracciamento_economico_attivo else "—"),
                        (riepilogo_3, "Ricavo utenti", f"€{ricavo_clienti_eur:.2f}" if tracciamento_economico_attivo else "—"),
                        (riepilogo_4, "Margine API stimato", f"€{margine_clienti_eur:.2f}" if tracciamento_economico_attivo else "—"),
                    ):
                        with colonna:
                            st.caption(etichetta)
                            st.markdown(f"**{valore}**")
                    if tracciamento_economico_attivo:
                        st.caption(
                            f"Solo utenti paganti: {crediti_addebitati} crediti · {unita_deepseek} unità DS "
                            f"· costo API ${costo_clienti_usd:.4f} (~€{costo_clienti_eur:.2f}) "
                            f"· margine {margine_percentuale:.1f}%. Account amministratore escluso dai ricavi."
                        )
                    else:
                        st.warning(
                            "Questo è storico senza classificazione amministratore/utente: i costi sono leggibili, "
                            "ma ricavi e margini affidabili saranno disponibili dopo la nuova migrazione."
                        )
                    st.caption(
                        f"Preventivi storici: {preventivi_totali} crediti · Token elaborati: "
                        f"{token_totali:,}".replace(",", ".") +
                        f" · Esiti riusciti: {chiamate_ok}/{len(utilizzi)} · "
                        f"Admin: {len(amministratore)} · Storico non classificato: {len(storico_non_classificato)}."
                    )
                    if base_economica:
                        def percentile(valori, quota):
                            ordinati = sorted(float(valore) for valore in valori)
                            if not ordinati:
                                return 0.0
                            posizione = (len(ordinati) - 1) * quota
                            basso = int(posizione)
                            alto = min(basso + 1, len(ordinati) - 1)
                            return ordinati[basso] + (ordinati[alto] - ordinati[basso]) * (posizione - basso)

                        per_funzione = {}
                        for voce in base_economica:
                            funzione = str(voce.get("operation", "ai_request") or "ai_request")
                            per_funzione.setdefault(funzione, []).append(voce)
                        sintesi_funzioni = []
                        for funzione, eventi in per_funzione.items():
                            costi = [numero(evento, "estimated_cost_usd") * cambio_usd_eur for evento in eventi]
                            ricavo = sum(valore_economico(evento) for evento in eventi)
                            costo = sum(costi)
                            margine = ricavo - costo
                            sintesi_funzioni.append({
                                "Funzione": funzione,
                                "Chiamate": len(eventi),
                                "Costo API €": round(costo, 4),
                                "Ricavo €": round(ricavo, 4),
                                "Margine €": round(margine, 4),
                                "Margine %": round((margine / ricavo * 100) if ricavo else 0.0, 1),
                                "P90 costo €": round(percentile(costi, 0.90), 4),
                                "P95 costo €": round(percentile(costi, 0.95), 4),
                                "Costo massimo €": round(max(costi, default=0.0), 4),
                            })
                        sintesi_funzioni.sort(key=lambda riga: riga["Costo API €"], reverse=True)
                        st.markdown("**Margine per funzione — solo attività cliente classificate**")
                        st.dataframe(sintesi_funzioni, use_container_width=True, hide_index=True)
                        anomalie = [
                            riga for riga in sintesi_funzioni
                            if riga["Ricavo €"] > 0 and (riga["Margine €"] < 0 or riga["Margine %"] < 20)
                        ]
                        if anomalie:
                            st.warning(
                                "Funzioni da controllare: il margine API è negativo oppure inferiore al 20%. "
                                "È un avviso economico: non modifica mai da solo il tariffario."
                            )
                    tabella = [
                        {
                            "Data": str(voce.get("created_at", ""))[:19].replace("T", " "),
                            "Utente": nome_utente_monitoraggio(voce),
                            "Tipo": {"customer": "Utente", "admin": "Amministratore"}.get(
                                voce.get("user_category", ""), "Storico"
                            ),
                            "Stato addebito": voce.get("billing_status", "storico"),
                            "Macro operazione": str(voce.get("macro_operation_id", ""))[:10] or "—",
                            "Operazione": voce.get("operation", ""),
                            "Passaggio": voce.get("event_kind", "api_call"),
                            "Cervello": voce.get("provider", ""),
                            "Token input": int(numero(voce, "input_tokens")),
                            "Token output": int(numero(voce, "output_tokens")),
                            "Preventivo": int(numero(voce, "credits_requested")),
                            "Addebitati": int(numero(voce, "credits_charged")),
                            "Unità DS": int(numero(voce, "deepseek_units")),
                            "Valore addebito €": round(valore_economico(voce), 4),
                            "Costo input $": round(numero(voce, "input_cost_usd"), 6),
                            "Costo output $": round(numero(voce, "output_cost_usd"), 6),
                            "Costo web $": round(numero(voce, "web_cost_usd"), 6),
                            "Costo API $": round(numero(voce, "estimated_cost_usd"), 6),
                            "Durata ms": int(numero(voce, "duration_ms")),
                            "Esito": "OK" if voce.get("success") else "Non riuscita",
                        }
                        for voce in utilizzi
                    ]
                    st.dataframe(tabella, use_container_width=True, hide_index=True)
                    buffer_csv = StringIO()
                    scrittore_csv = csv.DictWriter(buffer_csv, fieldnames=list(tabella[0].keys()))
                    scrittore_csv.writeheader()
                    scrittore_csv.writerows(tabella)
                    st.download_button(
                        "⬇️ Scarica il registro economico (.csv)",
                        data=buffer_csv.getvalue().encode("utf-8-sig"),
                        file_name="scrittore-site-registro-economico.csv",
                        mime="text/csv",
                        use_container_width=True,
                        key="commercial_download_economic_usage",
                    )

        apri_ricarica = bool(st.session_state.pop("commercial_open_topup", False))
        with st.container(key="ss_blocco_ricarica"), st.expander("Ricarica crediti", expanded=apri_ricarica):
            if is_admin:
                st.caption("Non sono necessari acquisti: questo account ha crediti illimitati.")
            elif _mode() == "demo":
                for key, package in PACKAGES.items():
                    if st.button(f"Aggiungi {package['credits']} crediti demo", key=f"demo_topup_{key}"):
                        _grant_demo_credits(package)
                        st.success("Crediti demo aggiunti.")
                        st.rerun()
            elif not is_admin and not _payments_enabled():
                st.caption("I pacchetti saranno disponibili dopo l'attivazione sicura dei pagamenti.")
            elif not is_admin:
                for key, package in PACKAGES.items():
                    label = f"{package['name']} — € {package['amount_cents'] / 100:.2f}".replace(".", ",")
                    if st.button(f"Acquista {label}", key=f"stripe_topup_{key}"):
                        try:
                            st.link_button("Apri pagamento sicuro", _create_checkout(key), type="primary")
                        except Exception as error:
                            st.error(str(error))

        if _mode() == "demo":
            with st.container(key="ss_blocco_movimenti"), st.expander("Movimenti", expanded=False):
                movements = st.session_state.get("commercial_demo_ledger", [])[-12:]
                st.write(movements or "Nessun movimento ancora.")

        messaggio_logout = st.session_state.pop("commercial_logout_error", "")
        if messaggio_logout:
            st.error(messaggio_logout)
        if _mode() != "demo" and st.button("Esci", key="commercial_logout", use_container_width=True):
            # La sidebar viene renderizzata prima dell'editor. Per includere
            # anche l'ultima modifica manuale, rimandiamo la chiusura alla fine
            # di questo rerun: lì l'app ricostruisce e conferma la fotografia
            # completa prima di cancellare il cookie della sessione.
            richiedi_logout_sicuro(user)
            st.rerun()


# ------------------------------------------------------------------
# Email agli utenti (pannello amministratore) e disiscrizione
# ------------------------------------------------------------------
CHIAVE_METADATA_DISISCRITTO = "ss_email_disiscritto"


def _chiave_firma_email() -> str:
    """Chiave per firmare i link di disiscrizione (mai mostrata agli utenti)."""
    return _secret("EMAIL_UNSUBSCRIBE_SECRET") or _secret("SUPABASE_SERVICE_ROLE_KEY")


def _utenti_auth() -> list[dict[str, Any]]:
    """Tutti gli account di Supabase Auth (paginati), con i loro metadati."""
    utenti: list[dict[str, Any]] = []
    for pagina in range(1, 51):
        risposta = _supabase("GET", "auth/v1/admin/users", params={"page": str(pagina), "per_page": "1000"}) or {}
        blocco = risposta.get("users", []) if isinstance(risposta, dict) else list(risposta or [])
        utenti.extend(blocco)
        if len(blocco) < 1000:
            break
    return utenti


def _email_disiscritte(utenti: list[dict[str, Any]]) -> set[str]:
    return {
        str(u.get("email", "")).strip().lower()
        for u in utenti
        if (u.get("user_metadata") or {}).get(CHIAVE_METADATA_DISISCRITTO)
    }


def _segna_disiscrizione(email: str) -> bool:
    """Registra nel profilo Supabase che l'utente non vuole più queste email."""
    email = email.strip().lower()
    for utente in _utenti_auth():
        if str(utente.get("email", "")).strip().lower() == email and utente.get("id"):
            metadati = dict(utente.get("user_metadata") or {})
            metadati[CHIAVE_METADATA_DISISCRITTO] = True
            _supabase("PUT", f"auth/v1/admin/users/{utente['id']}", payload={"user_metadata": metadati})
            return True
    return False


def _gestisci_disiscrizione_da_url() -> None:
    """Link "Non voglio più ricevere queste email": conferma e si ferma qui."""
    try:
        valore = st.query_params.get("disiscrivi", "")
        token = st.query_params.get("t", "")
    except Exception:
        return
    if not valore:
        return
    from email_admin import leggi_disiscrizione

    email = leggi_disiscrizione(valore, token, _chiave_firma_email())
    _stile_pagina_accesso()
    if not email:
        st.title("Link non valido")
        st.write("Il link di disiscrizione non è valido o è incompleto. Puoi scriverci con il pulsante Contatti.")
    else:
        try:
            _segna_disiscrizione(email)
            st.title("Fatto")
            st.write(f"Non invieremo più comunicazioni a **{email}**. Il tuo account e i tuoi progetti restano attivi.")
        except Exception:
            st.title("Riprova tra poco")
            st.write("Non è stato possibile registrare la richiesta in questo momento. Riprova più tardi.")
    if st.button("← Vai alla home", key="commercial_disiscrizione_home"):
        for chiave in ("disiscrivi", "t"):
            try:
                del st.query_params[chiave]
            except Exception:
                pass
        st.rerun()
    st.stop()


def _riquadro_avviso_nuovi_utenti(conf: dict[str, Any], utenti_auth: list[dict[str, Any]]) -> None:
    """Stato dell'avviso automatico per i nuovi iscritti, ultimi iscritti e invio di prova."""
    import email_admin

    spento = _secret("NOTIFICA_NUOVI_UTENTI").strip().lower() in {"false", "no", "0", "off"}
    destinatari = sorted(_admin_emails()) or [conf["utente"]]
    with st.container(border=True):
        st.markdown("**🔔 Avviso automatico per i nuovi iscritti**")
        if spento:
            st.caption("Spento (NOTIFICA_NUOVI_UTENTI = \"false\" nei Secrets).")
        else:
            st.caption(f"Attivo: a ogni nuova registrazione arriva un'email a {', '.join(destinatari)}.")
        recenti = sorted(
            (u for u in utenti_auth if u.get("email") and u.get("created_at")),
            key=lambda u: str(u.get("created_at")), reverse=True,
        )[:5]
        if recenti:
            righe = []
            for u in recenti:
                try:
                    from zoneinfo import ZoneInfo
                    quando = dt.datetime.fromisoformat(str(u["created_at"]).replace("Z", "+00:00")).astimezone(
                        ZoneInfo("Europe/Rome")).strftime("%d/%m/%Y %H:%M")
                except Exception:
                    quando = str(u["created_at"])[:16]
                righe.append(f"- {quando} · {u['email']}")
            st.caption("Ultimi iscritti:\n" + "\n".join(righe))
        if st.button("Invia un avviso di prova", key="commercial_admin_avviso_prova"):
            try:
                from zoneinfo import ZoneInfo
                quando = dt.datetime.now(ZoneInfo("Europe/Rome")).strftime("%d/%m/%Y alle %H:%M")
                email_admin.invia_avviso_nuovo_utente(
                    conf, destinatari, "utente-di-prova@esempio.it", quando + " (PROVA)", "",
                    _secret("APP_BASE_URL"),
                )
                st.success(f"Avviso di prova inviato a {', '.join(destinatari)}. Controlla la posta (anche Spam).")
            except Exception as error:
                st.error(f"Invio non riuscito: {type(error).__name__}: {error}")


def _pannello_email_utenti(profili_utenti: list[dict[str, Any]], user: dict[str, Any]) -> None:
    """Riquadro dell'amministratore per scrivere a tutti o ad alcuni utenti."""
    from email_admin import LIMITE_GIORNALIERO_GMAIL, configurazione_email, corpo_html, invia_a_tutti, link_disiscrizione

    conf = configurazione_email(_secret)
    if not conf:
        st.info(
            "Per inviare email serve la tua Gmail. Nei segreti di Streamlit aggiungi:\n\n"
            "`EMAIL_SMTP_USER = \"tuoindirizzo@gmail.com\"`\n\n"
            "`EMAIL_SMTP_PASSWORD = \"password per le app di Google\"`\n\n"
            "La password per le app si crea da myaccount.google.com → Sicurezza → Verifica in due passaggi → Password per le app."
        )
        return
    st.caption(f"Mittente: {conf['nome']} <{conf['utente']}>. Ogni persona riceve un'email separata, con il link per non riceverne più.")

    try:
        utenti_auth = _utenti_auth()
        disiscritti = _email_disiscritte(utenti_auth)
    except Exception as error:
        utenti_auth = []
        disiscritti = set()
        st.warning(f"Impossibile leggere le disiscrizioni: {error}")
    _riquadro_avviso_nuovi_utenti(conf, utenti_auth)
    tutte = sorted({str(p.get("email", "")).strip().lower() for p in profili_utenti if "@" in str(p.get("email", ""))})
    valide = [e for e in tutte if e not in disiscritti]
    mia_email = str(user.get("email", "")).strip().lower()

    scelta = st.radio(
        "Destinatari",
        ["tutti", "alcuni", "prova"],
        format_func=lambda v: {
            "tutti": f"Tutti gli utenti registrati ({len(valide)})",
            "alcuni": "Solo alcuni utenti",
            "prova": f"Solo a me, come prova ({mia_email or 'amministratore'})",
        }[v],
        key="commercial_admin_email_scelta",
    )
    if disiscritti:
        n = len(disiscritti)
        st.caption(f"{'Escluso 1 utente che ha' if n == 1 else f'Esclusi {n} utenti che hanno'} chiesto di non ricevere email.")
    if scelta == "tutti":
        destinatari = valide
    elif scelta == "alcuni":
        destinatari = st.multiselect("Scegli gli utenti", valide, key="commercial_admin_email_alcuni")
    else:
        destinatari = [mia_email] if mia_email else []

    oggetto = st.text_input("Oggetto", key="commercial_admin_email_oggetto", max_chars=150)
    testo = st.text_area(
        "Messaggio",
        key="commercial_admin_email_testo",
        height=220,
        help="Testo semplice. Lascia una riga vuota tra un paragrafo e l'altro.",
    )
    if oggetto.strip() and testo.strip():
        with st.expander("👁️ Anteprima dell'email", expanded=False):
            esempio = link_disiscrizione(_secret("APP_BASE_URL") or "https://scrittoresite.streamlit.app", "esempio@email.it", "anteprima")
            st.markdown(f"**Oggetto:** {oggetto}")
            st.html(corpo_html(testo, esempio, conf["nome"]))

    if len(destinatari) > LIMITE_GIORNALIERO_GMAIL - 50:
        st.warning(
            f"Gmail permette circa {LIMITE_GIORNALIERO_GMAIL} destinatari al giorno: con {len(destinatari)} "
            "l'invio potrebbe fermarsi a metà. Dividi l'invio in più giorni scegliendo \"Solo alcuni utenti\"."
        )
    conferma = True
    if len(destinatari) > 1:
        conferma = st.checkbox(f"Confermo l'invio a {len(destinatari)} persone", key="commercial_admin_email_conferma")
    pronto = bool(destinatari and oggetto.strip() and testo.strip() and conferma)
    if st.button(
        f"📤 Invia ({len(destinatari)})",
        type="primary",
        use_container_width=True,
        disabled=not pronto,
        key="commercial_admin_email_invia",
    ):
        barra = st.progress(0.0, text="Connessione a Gmail…")

        def avanzamento(fatti: int, totale: int, ultimo: str) -> None:
            barra.progress(fatti / max(totale, 1), text=f"Inviate {fatti} di {totale} · {ultimo}")

        try:
            esito = invia_a_tutti(
                conf, destinatari, oggetto, testo,
                _secret("APP_BASE_URL") or "https://scrittoresite.streamlit.app",
                _chiave_firma_email(), avanzamento,
            )
        except Exception as error:
            barra.empty()
            st.error(
                f"Gmail ha rifiutato la connessione: {error}. Controlla EMAIL_SMTP_USER e la password per le app."
            )
            return
        barra.empty()
        if esito["inviati"]:
            st.success(f"Email inviata a {len(esito['inviati'])} {'persona' if len(esito['inviati']) == 1 else 'persone'}.")
        if esito["falliti"]:
            st.error(f"Non inviata a {len(esito['falliti'])} indirizzi.")
            st.dataframe(
                [{"Email": email, "Motivo": motivo} for email, motivo in esito["falliti"]],
                use_container_width=True, hide_index=True,
            )
        if esito["inviati"] and len(destinatari) > 1:
            st.session_state.pop("commercial_admin_email_conferma", None)


INTERVALLO_RISVEGLIO_SUPABASE = 6 * 3600  # secondi


@st.cache_resource(show_spinner=False)
def _stato_risveglio_supabase() -> dict[str, Any]:
    """Stato condiviso da tutte le visite: quando è stato fatto l'ultimo controllo."""
    return {"ultimo": 0.0, "lock": threading.Lock()}


def _mantieni_attivo_supabase() -> None:
    """Evita che Supabase (piano gratuito) metta in pausa il progetto.

    Supabase mette in pausa i progetti gratuiti dopo 7 giorni senza attività.
    La home pubblica non legge il database, quindi le visite del controllo
    automatico di GitHub (ogni 2 ore) non bastavano. Qui, al massimo una volta
    ogni 6 ore, una visita qualsiasi fa una lettura minima (1 riga) in
    background: nessun ritardo per chi apre il sito, nessun dato mostrato.
    """
    import time

    stato = _stato_risveglio_supabase()
    adesso = time.time()
    with stato["lock"]:
        if adesso - stato["ultimo"] < INTERVALLO_RISVEGLIO_SUPABASE:
            return
        stato["ultimo"] = adesso
    url = f"{_secret('SUPABASE_URL').rstrip('/')}/rest/v1/writer_profiles"
    intestazioni = _supabase_headers()

    def _leggi() -> None:
        try:
            requests.get(url, headers=intestazioni, params={"select": "email", "limit": "1"}, timeout=20)
        except Exception:
            pass

    threading.Thread(target=_leggi, daemon=True).start()


def bootstrap_commercial_app() -> None:
    """Mostra la home pubblica, quindi accesso e area editor riservata."""
    try:
        recovery_requested = st.query_params.get("auth") == "recovery"
        logout_requested = st.query_params.get("logout") == "1"
    except Exception:
        recovery_requested = False
        logout_requested = False
    # Il parametro ?ref= viene raccolto prima della home e dell'accesso. Non
    # cambia alcun progetto: resta solo una preferenza temporanea per un
    # eventuale nuovo account creato in questa visita.
    _cattura_referral_dalla_url()
    # Link "Non voglio più ricevere queste email": pagina dedicata, poi si ferma.
    if _mode() != "demo" and _supabase_ready():
        _mantieni_attivo_supabase()
        _gestisci_disiscrizione_da_url()
    browser_action = _sincronizza_sessione_browser()
    if browser_action == "logout":
        # Il componente ha ricevuto il comando di cancellazione e riporta il
        # browser alla home. Non mostriamo per un istante l'area riservata.
        st.stop()
    if logout_requested:
        # Il browser arriva qui solo dopo aver cancellato la sua sessione
        # persistente. Ripuliamo anche l'eventuale sessione Streamlit residua
        # e togliamo subito il parametro tecnico dall'indirizzo.
        for chiave in list(st.session_state.keys()):
            if not chiave.startswith("commercial_"):
                del st.session_state[chiave]
        st.session_state.pop("commercial_user", None)
        st.session_state.pop("commercial_user_context", None)
        st.session_state.pop("commercial_show_auth", None)
        st.query_params.clear()
        st.rerun()
    if recovery_requested:
        st.session_state["commercial_show_auth"] = True
    elif _mode() != "demo" and not st.session_state.get("commercial_user"):
        _ripristina_sessione_browser()
    if (
        _mode() != "demo"
        and not st.session_state.get("commercial_user")
        and not st.session_state.get("commercial_show_auth")
    ):
        _landing_page()
        st.stop()
    st.session_state["commercial_user_context"] = _account_gate()
    # Mantiene l'accesso dopo un semplice refresh o il riavvio di Streamlit.
    # Se la sessione è stata rinnovata da Supabase, il token nel browser viene
    # aggiornato nel rerun successivo, solo se è effettivamente cambiato.
    token_corrente = st.session_state["commercial_user_context"].get("refresh_token", "")
    if token_corrente and token_corrente != _leggi_cookie_sessione():
        _scrivi_cookie_sessione(token_corrente)
    _process_checkout_return()
    _commerce_sidebar()


# Compatibilità con il nome già importato dal file dell'app commerciale.
bootstrap_commercial_test = bootstrap_commercial_app
