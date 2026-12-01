FROM python:3.14

#Sets working directory of the container to a new folder called app
WORKDIR /app

#Copies requirements.txt from current directory to container directory
COPY requirements.txt .

#Copies the schema so main.py can read this on startup
COPY schema.pgsql .

#CPU-only torch first: the default PyPI wheel bundles CUDA and adds gigabytes we'd never use.
#sentence-transformers in requirements.txt then sees torch already satisfied
RUN pip install --no-cache-dir torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu

#Installs all dependancies required onto the image 
RUN pip install --no-cache-dir -r requirements.txt

#Bake the embedding model into the image so containers don't download it on every cold start
ENV HF_HOME=/app/.hf_cache
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"

#Copies everything else from the current working directory to the contianer working directory
#Includes code, datasets, json file including parameters
COPY . .

#Run when container starts
#--host 0.0.0.0 makes uvicorn listen on all network interfaces: allows a communication channel between the container and outside it
#--port 8000 listens for incomin traffic on port 8000
#The retraining worker uses the same image with the command: python worker.py
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
