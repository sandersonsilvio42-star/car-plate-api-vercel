from flask import Flask, render_template, request, jsonify
from api_plate import fetch_data
import os

app = Flask(__name__)


@app.after_request
def _cors(resp):
    # O V8PRO chama esta API direto do navegador
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp

@app.route("/")
def home():
    return jsonify({"status": "API Online", "mensagem": "Car Plate API operante"}), 200

@app.route("/search")
def search_plate():
    # .strip() evita que um espaco no final da URL quebre a busca
    query = request.args.get('p', "").strip()
    
    if not query:
        return jsonify({'error': 'Parametro p (placa) e obrigatorio'}), 400

    try:
        result = fetch_data(query)
        if result and result.get("Modelo"):
            return jsonify({'data': result}), 200
        return jsonify({'error': 'Placa nao encontrada'}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 502

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port, debug=True)