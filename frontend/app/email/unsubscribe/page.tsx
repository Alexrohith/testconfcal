import EmailUnsubscribeExperience from "@/components/settings/EmailUnsubscribeExperience";

interface EmailUnsubscribePageProps {
  searchParams: Promise<{ token?: string | string[] }>;
}

const TOKEN_PATTERN = /^[A-Za-z0-9_-]{43}$/;

export default async function EmailUnsubscribePage({
  searchParams,
}: EmailUnsubscribePageProps) {
  const params = await searchParams;
  const token = typeof params.token === "string" && TOKEN_PATTERN.test(params.token)
    ? params.token
    : null;

  return <EmailUnsubscribeExperience token={token} />;
}
