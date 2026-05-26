import os
from collections import defaultdict

committee_stats = defaultdict(lambda: {'pdf': 0, 'docx': 0, 'size': 0})

for root, dirs, files in os.walk("IMO提案（2020-）"):
    for f in files:
        ext = f.split('.')[-1].lower()
        if ext in ('pdf', 'docx'):
            # Get committee name from path
            rel = os.path.relpath(root, "IMO提案（2020-）")
            parts = rel.replace('\\', '/').split('/')
            committee = parts[0] if parts else 'root'
            committee_stats[committee][ext] += 1
            try:
                committee_stats[committee]['size'] += os.path.getsize(os.path.join(root, f))
            except:
                pass

with open("imo_stats.txt", "w", encoding="utf-8") as out:
    out.write(f"{'Committee':<20} {'PDFs':>8} {'DOCXs':>8} {'Total':>8} {'SizeMB':>10}\n")
    out.write("-" * 60 + "\n")
    total_pdf, total_docx, total_size = 0, 0, 0
    for comm in sorted(committee_stats.keys()):
        s = committee_stats[comm]
        total = s['pdf'] + s['docx']
        size_mb = s['size'] / (1024*1024)
        out.write(f"{comm:<20} {s['pdf']:>8} {s['docx']:>8} {total:>8} {size_mb:>10.1f}\n")
        total_pdf += s['pdf']
        total_docx += s['docx']
        total_size += s['size']
    out.write("-" * 60 + "\n")
    out.write(f"{'TOTAL':<20} {total_pdf:>8} {total_docx:>8} {total_pdf+total_docx:>8} {total_size/(1024*1024):>10.1f}\n")

print("Stats saved to imo_stats.txt")
