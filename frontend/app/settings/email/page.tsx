import { redirect } from "next/navigation";
import EmailPreferencesSettings from "@/components/settings/EmailPreferencesSettings";
import { createClient } from "@/src/lib/supabase/server";

export default async function EmailSettingsPage() {
  const supabase = await createClient();
  const { data: claimsData, error: claimsError } = await supabase.auth.getClaims();
  if (claimsError || !claimsData?.claims) {
    redirect("/login?next=%2Fsettings%2Femail");
  }

  const { data: { user }, error: userError } = await supabase.auth.getUser();
  if (userError || !user) redirect("/login?next=%2Fsettings%2Femail");

  return <EmailPreferencesSettings />;
}
