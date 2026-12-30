// Node.js 22+ · One manual search, up to five jobs.
const token = process.env.APIFY_TOKEN?.trim();
if (!token) throw new Error("Set APIFY_TOKEN before running.");
const url = "https://api.apify.com/v2/actors/turquoise_trombone_nct~ashby-jobs-salary-bands/run-sync-get-dataset-items?format=json&maxTotalChargeUsd=0.01";
const input = {"boards":["openai"],"query":"","remote":false,"salaryOnly":true,"limit":5};

const response = await fetch(url, {
  method: "POST",
  headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
  body: JSON.stringify(input),
  redirect: "error",
  signal: AbortSignal.timeout(310_000),
});
if (!response.ok) throw new Error("Apify HTTP " + response.status);
const jobs = await response.json();
if (!Array.isArray(jobs) || jobs.length > input.limit) throw new Error("Unexpected dataset.");
console.log(JSON.stringify(jobs, null, 2));
