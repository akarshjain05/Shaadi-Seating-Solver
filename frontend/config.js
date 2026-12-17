// Where the API lives.
//  - Local run (uvicorn serves this folder too): leave API_BASE empty.
//  - After `sam deploy`: set it to the ApiUrl stack output, e.g.
//      https://abc123.execute-api.ap-south-1.amazonaws.com
//    scripts/deploy_frontend.sh does this for you.
window.SEATING_CONFIG = { API_BASE: "" };
