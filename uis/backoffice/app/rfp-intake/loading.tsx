import PageSkeleton from "@/components/PageSkeleton";
import PageHeader from "@/components/PageHeader";
import Card from "@/components/Card";

export default function LoadingRfpIntake() {
  return (
    <PageSkeleton loading>
      <div className="space-y-8">
        <PageHeader
          title="RFP Intake"
          description="Upload an incoming RFP (PDF) to classify it and route it to the right Brasaland departments."
        />
        <Card title="Upload a new RFP">
          <div className="flex items-center justify-between gap-4 p-4">
            <div className="h-4 w-2/3 rounded bg-zinc-200" />
            <div className="h-9 w-40 shrink-0 rounded-md bg-zinc-200" />
          </div>
        </Card>
        <p className="text-sm text-[#221810]/55">No RFPs uploaded yet this session.</p>
      </div>
    </PageSkeleton>
  );
}
