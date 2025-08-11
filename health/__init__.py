import azure.functions as func
import json

def main(req: func.HttpRequest) -> func.HttpResponse:
    return func.HttpResponse(json.dumps({"status":"ok","version":"1.0.0"}), mimetype="application/json")
