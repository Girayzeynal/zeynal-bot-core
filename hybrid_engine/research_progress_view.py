"""Render existing verified paired diagnostic data, no refit or archive read."""
def paired_details(last):
    lines=[]
    for g in (last.get('performance') or {}).get('groups',[]):
        a=g.get('paired_error_axes')
        if not a or g.get('league')!='NBA':continue
        lines.append('V1 / aday aynı maç hata eksenleri · n='+str(a['n'])+' · nedensellik kanıtı değil')
        lines.append('Toplam hata dağılımı SD: '+format(a['original_total_residual_sd'],'.2f')+' → '+format(a['candidate_total_residual_sd'],'.2f'))
        if a['quarters']:
            lines.append('Çeyrek toplam MAE ilk→aday: '+' | '.join(str(q['quarter'])+'Ç '+format(q['original_mae'],'.2f')+'→'+format(q['candidate_mae'],'.2f')+' (n='+str(q['n'])+')' for q in a['quarters']))
        for row in a['largest_regressions'][:3]:
            lines.append('Sapma: '+str(row['fixture_id'])+' · ilk '+format(row['original_error'],'+.2f')+' · aday '+format(row['candidate_error'],'+.2f'))
        lines.append('Katsayı değişikliği/kalibrasyon uygulanmadı.')
    return lines
