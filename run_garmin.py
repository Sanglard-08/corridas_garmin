import os
import json
import time
import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import create_engine
from garminconnect import Garmin
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

# --- CARREGA VARIÁVEIS DE AMBIENTE ---
load_dotenv()
EMAIL = os.getenv("GARMIN_EMAIL")
PASSWORD = os.getenv("GARMIN_PASSWORD")
SESSION_FILE = os.getenv("GARMIN_SESSION_FILE", "session.json")

PG_USER = os.getenv("PG_USER")
PG_PASSWORD = os.getenv("PG_PASSWORD")
PG_HOST = os.getenv("PG_HOST")
PG_PORT = os.getenv("PG_PORT", 5432)
PG_DB = os.getenv("PG_DB")

TABLE_NAME = "activities"
SCHEMA_NAME = "public"

# --- FUNÇÃO PARA LOGIN GARMIN ---
def get_api():
    api = Garmin(EMAIL, PASSWORD)
    
    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                api.session_data = json.load(f)
        except Exception as e:
            print("Não foi possível carregar session:", e)
            
    try:
        print("DEBUG: Tentando login no Garmin...")
        api.login()
        print("DEBUG: Login no Garmin efetuado com sucesso.")
    except GarminConnectAuthenticationError:
        print(" ERRO - AUTENTICAÇÃO GARMIN. Verifique GARMIN_EMAIL e GARMIN_PASSWORD no .env.")
        raise
    except Exception as e:
        print(" ERRO - Conexão Garmin:", e)
        raise
    return api

# --- FUNÇÃO PARA BAIXAR ATIVIDADES ---
def fetch_all_activities(api, limit=100):
    all_acts = []
    start = 0
    print("DEBUG: Iniciando download de atividades...")
    while True:
        batch = api.get_activities(start, limit)
        if not batch:
            break
        all_acts.extend(batch)
        start += len(batch)
        if len(batch) < limit:
            break
        time.sleep(1)
    print(f"DEBUG: Download concluído. Total de {len(all_acts)} atividades.")
    return all_acts

# --- PROCESSAMENTO DE DADOS (AGORA COM PACE EM DUAS COLUNAS NUMÉRICAS) ---
def process_activities(rows):
    df = pd.DataFrame(rows)
    print("Colunas disponíveis (brutas):", df.columns.tolist())

    # 1. Tipo de atividade: Extrai o 'typeKey'
    if "activityType" in df.columns:
        df["activityType"] = df["activityType"].apply(
            lambda x: x.get("typeKey") if isinstance(x, dict) and "typeKey" in x else x
        )
    
    # 2. EXTRAÇÃO E LIMPEZA DA CIDADE
    if 'activityName' in df.columns:
        # Usa regex para remover a última palavra (tipo de atividade)
        df['city'] = df['activityName'].str.replace(r'\s+[A-Za-z]+$', '', regex=True)
        
        # Limpeza para remover hifens ou espaços soltos no final (ex: "Vila Velha - " -> "Vila Velha")
        df['city'] = df['city'].str.replace(r'[\s-]+$', '', regex=True).str.strip()
        
        # Converte strings vazias para NaN (nulo)
        df.loc[df['city'] == '', 'city'] = pd.NA 

        # Filtra e substitui nomes de atividades que são só lixo (Base, Cardio, etc.) por valor nulo
        genericos = ['Base', 'Corrida', 'Cardio', 'Corrida em']
        df.loc[df['city'].isin(genericos), 'city'] = pd.NA


    # 3. Distância: Conversão para km
    if "distance" in df.columns:
        df["distance"] = pd.to_numeric(df["distance"], errors="coerce")
        df["distance_m_arred"] = df["distance"].round(0).astype("Int64")
        
        # Valor de ALTA PRECISÃO para o cálculo do pace (INTERNO)
        distance_km_full = (df["distance"] / 1000.0)
        # Coluna final (Mantida com round(2))
        df["distance_km"] = distance_km_full.round(2)


    # 4. Duração: Conversão para minutos
    DURATION_FIELD = "duration" if "duration" in df.columns else "elapsedDuration"
    
    if DURATION_FIELD in df.columns:
        med = df[DURATION_FIELD].median() if not df[DURATION_FIELD].isna().all() else 0
        df["duration_sec"] = df[DURATION_FIELD] / 1000.0 if med > 1e5 else df[DURATION_FIELD]
        
        # Valor de ALTA PRECISÃO para o cálculo do pace (INTERNO)
        duration_min_full = (df["duration_sec"] / 60.0) 
        # Coluna final (Mantida com round(2))
        df["duration_min"] = duration_min_full.round(2)
        
    # 5. TRATAMENTO DE VELOCIDADE: m/s para km/h
    if "maxSpeed" in df.columns:
        df["maxSpeed_kmh"] = (df["maxSpeed"] * 3.6).round(2)

    # 6. Pace: CÁLCULO E CRIAÇÃO DE DUAS COLUNAS NUMÉRICAS (MINUTOS e SEGUNDOS)
    if "distance_km" in df.columns and "duration_min" in df.columns:
        
        # O valor base para o cálculo: Pace em minutos decimais (usando alta precisão interna)
        dist_base = df.get("distance_km_full", df["distance_km"])
        dura_base = df.get("duration_min_full", df["duration_min"])

        pace_decimal = dura_base / (dist_base.replace(0, pd.NA).fillna(1e-6))
        pace_decimal.loc[dist_base == 0] = pd.NA
        
        # 1. Separa a parte inteira (minutos)
        pace_minutos = pace_decimal.fillna(0).astype(int)
        
        # 2. Separa a parte decimal, converte para segundos
        fracao_minuto = pace_decimal - pace_minutos
        # O arredondamento é feito aqui para evitar 5.99999 que viraria 5,59 (5 min 59 seg)
        pace_segundos = (fracao_minuto * 60).round(0).astype("Int64")
        
        # 3. Ajuste para 60 segundos (Ex: 5:60 deve virar 6:00)
        ajuste_min = (pace_segundos >= 60)
        pace_minutos.loc[ajuste_min] += 1
        pace_segundos.loc[ajuste_min] = 0
        
        # CRIA AS DUAS COLUNAS FINAIS NO DATAFRAME
        df["pace_minutos"] = pace_minutos
        df["pace_segundos"] = pace_segundos


    # 7. Data e hora
    if "startTimeLocal" in df.columns:
        df["startTimeLocal"] = pd.to_datetime(df["startTimeLocal"])
        df["start_date"] = df["startTimeLocal"].dt.date
        df["start_time"] = df["startTimeLocal"].dt.strftime("%H:%M:%S")

    # 8. Filtra colunas: Colunas finais para o PostgreSQL
    wanted = [
        "activityType", 
        "city",         
        "start_date",
        "start_time",
        "calories",
        "maxSpeed_kmh", 
        "steps",
        "distance_km",
        "duration_min",
        "pace_minutos",   # NOVO: Parte inteira do pace (ex: 5)
        "pace_segundos",  # NOVO: Segundos do pace (ex: 43)
    ]
    cols = [c for c in wanted if c in df.columns]
    df = df[cols].copy()
    print("Colunas disponíveis (após filtro):", df.columns.tolist())
    return df

# --- FUNÇÃO PRINCIPAL ---
def main():
    if not all([EMAIL, PASSWORD]):
        raise SystemExit("Defina GARMIN_EMAIL e GARMIN_PASSWORD no .env")
    if not all([PG_USER, PG_PASSWORD, PG_HOST, PG_DB]):
        raise SystemExit("Defina todas as variáveis do PostgreSQL no .env")

    try:
        api = get_api()
    except Exception:
        return

    rows = fetch_all_activities(api)
    
    # Salva sessão Garmin
    try:
        with open(SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump(api.session_data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("Não foi possível salvar session:", e)

    df = process_activities(rows)
    print(f"DEBUG: Processamento concluído. Total de linhas: {len(df)}")
    print(df.head())

    # --- CONEXÃO COM POSTGRESQL ---
    DATABASE_URL = f"postgresql+psycopg2://{PG_USER}:{PG_PASSWORD}@{PG_HOST}:{PG_PORT}/{PG_DB}"
    try:
        engine = create_engine(DATABASE_URL)
        with engine.connect() as connection:
             print(" Conexão com PostgreSQL estabelecida com sucesso!")

             # Salva DataFrame
             # NOTE: O Pandas/SQLAlchemy irá deduzir o tipo de dado como INTEGER
             # para pace_minutos e pace_segundos, que é o ideal.
             df.to_sql(
                 TABLE_NAME,
                 connection,
                 schema=SCHEMA_NAME,
                 if_exists="replace",
                 index=False,
             )
             print(f" {len(df)} registros salvos na tabela '{SCHEMA_NAME}.{TABLE_NAME}'.")
    except Exception as e:
        print(" Erro ao salvar no PostgreSQL:", e)


if __name__ == "__main__":
    main()